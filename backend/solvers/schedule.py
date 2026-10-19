"""Timing rules shared by the routing solver and the greedy fallback.

A visit may start at s only if s and s + visit_minutes both fall inside one opening window, and
inside the day. Both solvers lay out a day's stops with `forward_pass`, which starts every visit
as early as possible; that is what makes the times in a plan checkable by hand.
"""

from collections.abc import Sequence
from datetime import date

from backend.solvers.models import (
    Candidate,
    Hotel,
    Minutes,
    PlannedDay,
    PlannedStop,
    TimeWindow,
    TravelMatrix,
    TripSpec,
)

Interval = tuple[Minutes, Minutes]  # inclusive range of allowed visit start times


def start_intervals(candidate: Candidate, day: date, trip: TripSpec) -> list[Interval]:
    """When a visit to `candidate` may start on `day`: sorted, non-overlapping, possibly empty."""
    intervals = []
    for window in candidate.windows.get(day, ()):
        earliest = max(window.opens, trip.day_start)
        latest = min(window.closes, trip.day_end) - candidate.visit_minutes
        if earliest <= latest:
            intervals.append((earliest, latest))
    return _merge(intervals)


def open_during_day(candidate: Candidate, day: date, trip: TripSpec) -> bool:
    """Whether any window overlaps the day at all, regardless of visit length."""
    return any(_overlaps(w, trip.day_start, trip.day_end) for w in candidate.windows.get(day, ()))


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
) -> PlannedDay | None:
    """Times for visiting `order` from the hotel and back, each visit as early as possible.
    None if the order can't be done that day."""
    now, here, travel_total = trip.day_start, hotel.place_id, 0
    stops = []
    for candidate in order:
        walk = matrix.minutes(here, candidate.place_id)
        if walk is None:
            return None
        start = earliest_start(start_intervals(candidate, day, trip), now + walk)
        if start is None:
            return None
        stops.append(PlannedStop(candidate.place_id, start, start + candidate.visit_minutes, walk))
        now, here, travel_total = (
            start + candidate.visit_minutes,
            candidate.place_id,
            travel_total + walk,
        )
    back = matrix.minutes(here, hotel.place_id)
    if back is None or now + back > trip.day_end:
        return None
    return PlannedDay(day, hotel.place_id, tuple(stops), travel_total + back)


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
