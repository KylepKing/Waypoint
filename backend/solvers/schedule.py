"""Timing rules shared by the routing solver and the greedy fallback.

A visit may start at s only if s and s + visit_minutes both fall inside one opening window, and
inside the day. A place to eat (`Candidate.meal`) must also fit entirely inside one of the trip's
meal slots, and a day holds at most one meal per slot; with no slots configured, meals are ordinary
stops. Both solvers lay out a day's stops with `forward_pass`, which starts every visit as early as
possible; that is what makes the times in a plan checkable by hand.
"""

from collections.abc import Sequence
from datetime import date

from backend.solvers.models import (
    Candidate,
    Hotel,
    MealSlot,
    Minutes,
    PlannedDay,
    PlannedStop,
    TimeWindow,
    TravelMatrix,
    TripSpec,
)

Interval = tuple[Minutes, Minutes]  # inclusive range of allowed visit start times


def slots_for(candidate: Candidate, trip: TripSpec) -> list[MealSlot | None]:
    """The slots a visit may fill: every meal slot for a place to eat, else just "no slot"."""
    if candidate.meal and trip.meals:
        return list(trip.meals)
    return [None]


def start_intervals(
    candidate: Candidate, day: date, trip: TripSpec, slot: MealSlot | None = None
) -> list[Interval]:
    """When a visit to `candidate` may start on `day` (inside `slot`, if given): sorted,
    non-overlapping, possibly empty."""
    day_start, day_end = trip.window(day)
    if slot is not None:
        day_start, day_end = max(day_start, slot.start), min(day_end, slot.end)
    if candidate.bar:  # evenings only, and only on a going-out night
        if trip.bars_on(day) <= 0:
            return []
        day_start = max(day_start, trip.evening_from)
    intervals = []
    for window in candidate.windows.get(day, ()):
        earliest = max(window.opens, day_start)
        latest = min(window.closes, day_end) - candidate.visit_minutes
        if earliest <= latest:
            intervals.append((earliest, latest))
    return _outside_free_time(_merge(intervals), candidate.visit_minutes, trip.free_blocks)


def open_during_day(candidate: Candidate, day: date, trip: TripSpec) -> bool:
    """Whether any window overlaps the day at all, regardless of visit length or meal slots."""
    start, end = trip.window(day)
    return any(_overlaps(w, start, end) for w in candidate.windows.get(day, ()))


def earliest_start(intervals: Sequence[Interval], arrival: Minutes) -> Minutes | None:
    for lo, hi in intervals:
        if arrival <= hi:
            return max(lo, arrival)
    return None


def forward_pass(
    order: Sequence[Candidate],
    day: date,
    hotel: Hotel,
    trip: TripSpec,
    matrix: TravelMatrix,
    slots: Sequence[MealSlot | None] | None = None,
) -> PlannedDay | None:
    """Times for visiting `order` from the hotel and back, each visit as early as possible.
    `slots[i]` is the meal slot stop i fills, if any. None if the order can't be done that day."""
    slots = slots if slots is not None else [None] * len(order)
    taken = [s.name for s in slots if s is not None]
    if len(taken) != len(set(taken)):
        return None  # two meals in one slot
    now, day_end = trip.window(day)
    here, travel_total = hotel.place_id, 0
    stops = []
    for candidate, slot in zip(order, slots, strict=True):
        if candidate.meal and trip.meals and slot is None:
            return None  # a place to eat outside any meal slot
        walk = matrix.minutes(here, candidate.place_id)
        if walk is None:
            return None
        start = earliest_start(start_intervals(candidate, day, trip, slot), now + walk)
        if start is None:
            return None
        end = start + candidate.visit_minutes
        stops.append(PlannedStop(candidate.place_id, start, end, walk, slot.name if slot else None))
        now, here, travel_total = end, candidate.place_id, travel_total + walk
    back = matrix.minutes(here, hotel.place_id)
    if back is None or now + back > day_end:
        return None
    return PlannedDay(day, hotel.place_id, tuple(stops), travel_total + back)


def _outside_free_time(
    intervals: list[Interval], visit: Minutes, blocks: Sequence[tuple[Minutes, Minutes]]
) -> list[Interval]:
    """Start times whose visit doesn't overlap any block of free time: a visit starting at s runs
    s..s+visit, so it may start up to `visit` before a block ends... no: it must end by the block's
    start, or start at or after its end."""
    for block_start, block_end in blocks:
        kept: list[Interval] = []
        for lo, hi in intervals:
            if lo <= block_start - visit:  # the part that ends before the block starts
                kept.append((lo, min(hi, block_start - visit)))
            if hi >= block_end:  # the part that starts once the block is over
                kept.append((max(lo, block_end), hi))
        intervals = kept
    return intervals


def _merge(intervals: list[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for lo, hi in sorted(intervals):
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _overlaps(window: TimeWindow, start: Minutes, end: Minutes) -> bool:
    return window.opens < end and window.closes > start
