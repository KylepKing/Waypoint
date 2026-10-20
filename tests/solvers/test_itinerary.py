import time as clock

from backend.solvers import itinerary
from backend.solvers.itinerary import SolveOptions
from backend.solvers.models import Candidate, Hotel, SolveResult, TravelMatrix, TripSpec
from tests.solvers.fixtures import (
    MON,
    TUE,
    WED,
    assert_valid,
    every_day,
    hotel,
    place,
    straight_line_matrix,
    trip,
    window,
)

FAST = SolveOptions(time_limit_seconds=2, search="greedy")


def solve(
    spec: TripSpec,
    h: Hotel,
    cands: list[Candidate],
    matrix: TravelMatrix | None = None,
    options: SolveOptions = FAST,
) -> SolveResult:
    matrix = matrix or straight_line_matrix(h, *cands)
    result = itinerary.solve(spec, h, cands, matrix, options)
    assert_valid(result, spec, cands, matrix)
    return result


def visited(result: SolveResult) -> set[str]:
    return {s.place_id for d in result.days for s in d.stops}


def test_everything_fits_in_an_easy_day() -> None:
    h = hotel()
    cands = [place("a", 300), place("b", 600, 200), place("c", -400, 100)]
    result = solve(trip(MON), h, cands)
    assert result.status in ("optimal", "feasible")
    assert visited(result) == {"a", "b", "c"}
    assert result.dropped == ()
    assert result.binding_constraint is None


def test_visit_waits_for_opening_time() -> None:
    late = place("late", 200, windows=every_day(window("14:00", "16:00")))
    result = solve(trip(MON), hotel(), [late])
    (stop,) = result.days[0].stops
    assert stop.arrival >= 14 * 60 and stop.departure <= 16 * 60


def test_a_place_closed_one_day_goes_on_another() -> None:
    tue_only = place("museum", 300, windows={TUE: (window("10:00", "17:00"),)})
    result = solve(trip(MON, TUE), hotel(), [tue_only])
    assert [d.date for d in result.days if d.stops] == [TUE]


def test_closed_every_day_is_dropped_as_closed() -> None:
    result = solve(trip(MON, TUE), hotel(), [place("shut", 300, windows={})])
    assert [(d.place_id, d.reason) for d in result.dropped] == [("shut", "closed")]


def test_window_too_short_for_the_visit_is_no_room_not_closed() -> None:
    brief = place("brief", 300, visit=120, windows=every_day(window("10:00", "11:00")))
    result = solve(trip(MON), hotel(), [brief])
    assert [(d.place_id, d.reason) for d in result.dropped] == [("brief", "no_room")]


def test_split_shift_visit_lands_inside_one_shift() -> None:
    two_shifts = every_day(window("11:00", "14:00"), window("17:00", "22:00"))
    lunch = place("lunch", 300, visit=90, windows=two_shifts)
    morning = [place(f"f{i}", 100 * i, visit=60, value=90) for i in range(1, 4)]
    result = solve(trip(MON, start="11:00"), hotel(), [lunch, *morning])
    assert "lunch" in visited(result)  # assert_valid has checked it sits inside a single shift


def test_overnight_window_counts_until_day_end() -> None:
    bar = place("bar", 300, visit=60, windows=every_day(window("22:00", "02:00", crosses=True)))
    result = solve(trip(MON, start="21:00", end="23:59"), hotel(), [bar])
    (stop,) = result.days[0].stops
    assert stop.arrival >= 22 * 60


def test_full_day_drops_the_lowest_value_stops() -> None:
    # Eight 2-hour visits cannot fit in one 9:00-22:00 day, so the least valuable go.
    cands = [place(f"p{v}", 50 * v, visit=120, value=v * 10) for v in range(1, 9)]
    result = solve(trip(MON), hotel(), cands)
    kept = visited(result)
    dropped = {d.place_id for d in result.dropped}
    assert dropped and kept
    assert min(int(p[1:]) for p in kept) > max(int(p[1:]) for p in dropped)
    assert all(d.reason == "no_room" for d in result.dropped)


def test_more_than_a_day_of_stops_spreads_across_days_without_repeats() -> None:
    # 12 two-hour visits: about 6 fit in a day, so they need more than one.
    cands = [place(f"p{i}", 150 * (i % 5), 150 * (i // 5), visit=120) for i in range(12)]
    result = solve(trip(MON, TUE, WED), hotel(), cands)
    assert visited(result) == {c.place_id for c in cands}
    assert sum(len(d.stops) for d in result.days) == 12
    assert sum(1 for d in result.days if d.stops) >= 2


def test_must_include_wins_over_higher_value_stops() -> None:
    must = place("must", 2000, visit=240, value=0, must=True)
    rivals = [place(f"r{i}", 100 * i, visit=180, value=100) for i in range(1, 5)]
    result = solve(trip(MON), hotel(), [must, *rivals])
    assert result.status in ("optimal", "feasible")
    assert "must" in visited(result)


def test_impossible_must_include_is_infeasible_and_named() -> None:
    must = place("cathedral", 300, must=True, windows={})
    result = solve(trip(MON, TUE), hotel(), [must, place("other", 200)])
    assert result.status == "infeasible"
    assert result.binding_constraint == "must_include: Cathedral (closed on every day of the trip)"
    assert "other" in visited(result)  # the rest of the plan survives, to show or to relax


def test_unroutable_place_is_dropped_as_unreachable() -> None:
    h, island = hotel(), place("island", 500)
    matrix = straight_line_matrix(h, island, blocked=frozenset({frozenset({"hotel", "island"})}))
    result = solve(trip(MON), h, [island], matrix)
    assert [(d.place_id, d.reason) for d in result.dropped] == [("island", "unreachable")]


def test_cost_counts_hotel_nights_and_stops_per_traveler() -> None:
    cands = [place("tour", 300, price=3000), place("free", 200)]
    result = solve(trip(MON, TUE, travelers=2), hotel(price=20000), cands)
    assert result.cost_cents == 2 * 20000 + 2 * 3000


def test_no_candidates_is_a_valid_empty_plan() -> None:
    result = solve(trip(MON, TUE), hotel(), [])
    assert result.status == "feasible" and visited(result) == set()


def test_respects_its_time_limit() -> None:
    cands = [
        place(f"p{i}", 120 * (i % 12) - 700, 120 * (i // 12) - 500, visit=45, value=(i * 37) % 100)
        for i in range(120)
    ]
    started = clock.monotonic()
    result = solve(trip(MON, TUE, WED), hotel(), cands, options=SolveOptions(time_limit_seconds=1))
    elapsed = clock.monotonic() - started
    assert elapsed < 3, f"took {elapsed:.1f}s with a 1s limit"
    assert result.status in ("optimal", "feasible", "timeout")
    assert len(visited(result)) > 20
