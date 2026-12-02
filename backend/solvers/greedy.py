"""The fallback scheduler, for when routing times out or errors. Deterministic, fast, never raises.

Must-include places first, then places to eat (so lunch and dinner get their slots before the day
fills up), then the rest by value. Each day is filled in turn: walk the list and
insert each place wherever in the day it adds the least walking, if a visit can start once we get
there and we can still walk back to the hotel by day_end. A place to eat also needs a free meal slot
that day. Not optimal: placed stops are never revisited, so it walks more than the routing solver
would. Its times obey the same rules (schedule.py), so its plans are just as valid.
"""

from datetime import date

from backend.solvers.itinerary import assemble
from backend.solvers.models import (
    Candidate,
    DropReason,
    Hotel,
    MealSlot,
    PlannedDay,
    SolveResult,
    TravelMatrix,
    TripSpec,
)
from backend.solvers.schedule import forward_pass, open_during_day, slots_for, start_intervals


def solve(
    trip: TripSpec, hotel: Hotel, candidates: list[Candidate], matrix: TravelMatrix
) -> SolveResult:
    order = sorted(
        range(len(candidates)),
        key=lambda i: (
            not candidates[i].must_include,
            not (candidates[i].meal and trip.meals),
            -candidates[i].value,
            candidates[i].place_id,
        ),
    )
    used: set[int] = set()
    days: list[PlannedDay] = []
    for day in trip.dates:
        stops: list[Candidate] = []
        slots: list[MealSlot | None] = []
        plan = forward_pass(stops, day, hotel, trip, matrix, slots)
        for i in order:
            if i in used:
                continue
            best = _best_insertion(candidates[i], stops, slots, day, hotel, trip, matrix)
            if best is not None:
                plan, stops, slots = best
                used.add(i)
        assert plan is not None  # an empty day always fits: hotel to hotel
        days.append(plan)

    unplaceable: dict[int, DropReason] = {}
    for i, c in enumerate(candidates):
        if matrix.minutes(hotel.place_id, c.place_id) is None:
            unplaceable[i] = "unreachable"
        elif not any(open_during_day(c, day, trip) for day in trip.dates):
            unplaceable[i] = "closed"
    return assemble("feasible", trip, hotel, candidates, days, unplaceable, None, "greedy")


def _best_insertion(
    candidate: Candidate,
    stops: list[Candidate],
    slots: list[MealSlot | None],
    day: date,
    hotel: Hotel,
    trip: TripSpec,
    matrix: TravelMatrix,
) -> tuple[PlannedDay, list[Candidate], list[MealSlot | None]] | None:
    """The cheapest valid place in the day for `candidate`, in walking minutes, or None."""
    best: tuple[PlannedDay, list[Candidate], list[MealSlot | None]] | None = None
    if trip.max_stops is not None and len(stops) >= trip.max_stops:
        return None  # the day is as full as the traveler's pace allows
    if candidate.bar and sum(s.bar for s in stops) >= trip.bars_on(day):
        return None
    for slot in slots_for(candidate, trip):
        if slot is not None and slot in slots:
            continue
        if not start_intervals(candidate, day, trip, slot):
            continue
        for position in range(len(stops) + 1):
            new_stops = [*stops[:position], candidate, *stops[position:]]
            new_slots = [*slots[:position], slot, *slots[position:]]
            plan = forward_pass(new_stops, day, hotel, trip, matrix, new_slots)
            if plan is not None and (best is None or plan.travel_minutes < best[0].travel_minutes):
                best = (plan, new_stops, new_slots)
    return best
