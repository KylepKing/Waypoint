"""The fallback scheduler, for when routing times out or errors. Deterministic, fast, never raises.

Must-include places first, then the rest by value. Each day is filled in turn: walk the list and
append the next place if a visit can start once we get there and we can still walk back to the
hotel by day_end. Not optimal: it never reorders stops already placed, so it walks more than the
routing solver would. Its times obey the same rules (schedule.py), so its plans are just as valid.
"""

from backend.solvers.itinerary import assemble
from backend.solvers.models import (
    Candidate,
    DropReason,
    Hotel,
    PlannedDay,
    SolveResult,
    TravelMatrix,
    TripSpec,
)
from backend.solvers.schedule import forward_pass, open_during_day, start_intervals


def solve(
    trip: TripSpec, hotel: Hotel, candidates: list[Candidate], matrix: TravelMatrix
) -> SolveResult:
    order = sorted(
        range(len(candidates)),
        key=lambda i: (
            not candidates[i].must_include,
            -candidates[i].value,
            candidates[i].place_id,
        ),
    )
    used: set[int] = set()
    days: list[PlannedDay] = []
    for day in trip.dates:
        chosen: list[Candidate] = []
        plan = forward_pass(chosen, day, hotel, trip, matrix)
        for i in order:
            if i in used or not start_intervals(candidates[i], day, trip):
                continue
            attempt = forward_pass([*chosen, candidates[i]], day, hotel, trip, matrix)
            if attempt is not None:
                chosen.append(candidates[i])
                used.add(i)
                plan = attempt
        assert plan is not None  # an empty day always fits: hotel to hotel
        days.append(plan)

    unplaceable: dict[int, DropReason] = {}
    for i, c in enumerate(candidates):
        if matrix.minutes(hotel.place_id, c.place_id) is None:
            unplaceable[i] = "unreachable"
        elif not any(open_during_day(c, day, trip) for day in trip.dates):
            unplaceable[i] = "closed"
    return assemble("feasible", trip, hotel, candidates, days, unplaceable, None, "greedy")
