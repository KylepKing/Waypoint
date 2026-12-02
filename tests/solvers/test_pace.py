"""Pace, nights out and free time (decision 13): a cap on stops a day, bars only from dinner on and
only on going-out nights, and blocks of the day kept free."""

from dataclasses import replace

from backend.solvers import greedy, itinerary
from backend.solvers.itinerary import SolveOptions
from backend.solvers.models import Candidate, SolveResult, TripSpec
from tests.solvers.fixtures import MON, TUE, assert_valid, hotel, place, straight_line_matrix, trip

FAST = SolveOptions(time_limit_seconds=2, search="greedy")


def both_solvers(spec: TripSpec, cands: list[Candidate]) -> list[SolveResult]:
    h = hotel()
    matrix = straight_line_matrix(h, *cands)
    results = [itinerary.solve(spec, h, cands, matrix, FAST), greedy.solve(spec, h, cands, matrix)]
    for result in results:
        assert_valid(result, spec, cands, matrix)
    return results


def bar(pid: str, east_m: float) -> Candidate:
    return replace(place(pid, east_m, visit=90, value=100), bar=True)


def test_a_relaxed_day_holds_at_most_its_stops() -> None:
    sights = [place(f"s{i}", 80 * i, visit=30, value=100) for i in range(12)]
    spec = replace(trip(MON), max_stops=5)
    for result in both_solvers(spec, sights):
        assert len(result.days[0].stops) == 5


def test_bars_only_from_the_evening_and_only_on_nights_out() -> None:
    bars = [bar(f"b{i}", 100 * i) for i in range(6)]
    spec = replace(trip(MON, TUE, end="23:59"), nightlife={MON: 0, TUE: 2})
    for result in both_solvers(spec, bars):
        monday, tuesday = result.days
        assert monday.stops == ()
        assert len(tuesday.stops) == 2
        assert all(s.arrival >= spec.evening_from for s in tuesday.stops)


def test_without_an_answer_a_night_holds_a_couple_of_bars() -> None:
    bars = [bar(f"b{i}", 100 * i) for i in range(6)]
    for result in both_solvers(trip(MON, end="23:59"), bars):
        assert len(result.days[0].stops) == 2


def test_nothing_is_planned_in_a_free_block() -> None:
    sights = [place(f"s{i}", 80 * i, visit=60, value=100) for i in range(10)]
    free = (13 * 60, 17 * 60)
    spec = replace(trip(MON, end="20:00", meals=()), free_blocks=(free,))
    for result in both_solvers(spec, sights):
        stops = result.days[0].stops
        assert stops
        assert all(s.departure <= free[0] or s.arrival >= free[1] for s in stops)
