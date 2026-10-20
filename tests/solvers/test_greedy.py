from backend.solvers import greedy
from backend.solvers.models import Candidate, Hotel, SolveResult, TravelMatrix, TripSpec
from tests.solvers.fixtures import (
    MON,
    TUE,
    assert_valid,
    every_day,
    hotel,
    place,
    straight_line_matrix,
    trip,
    window,
)


def run(
    spec: TripSpec, h: Hotel, cands: list[Candidate], matrix: TravelMatrix | None = None
) -> SolveResult:
    matrix = matrix or straight_line_matrix(h, *cands)
    result = greedy.solve(spec, h, cands, matrix)
    assert_valid(result, spec, cands, matrix)
    assert result.solver == "greedy"
    return result


def test_fills_days_with_valid_times() -> None:
    cands = [place(f"p{i}", 200 * i, visit=90, value=i * 10) for i in range(10)]
    result = run(trip(MON, TUE), hotel(), cands)
    assert all(day.stops for day in result.days)


def test_highest_value_goes_first() -> None:
    cands = [place(f"p{v}", 100 * v, visit=240, value=v * 10) for v in range(1, 6)]
    result = run(trip(MON), hotel(), cands)
    assert {s.place_id for s in result.days[0].stops} == {"p5", "p4", "p3"}


def test_must_include_goes_before_value() -> None:
    cands = [
        place("big", 100, visit=600, value=100),
        place("must", 200, visit=600, value=0, must=True),
    ]
    result = run(trip(MON), hotel(), cands)
    assert [s.place_id for s in result.days[0].stops] == ["must"]


def test_waits_for_opening_and_skips_closed() -> None:
    cands = [
        place("late", 100, windows=every_day(window("15:00", "18:00"))),
        place("shut", 200, windows={}),
    ]
    result = run(trip(MON), hotel(), cands)
    assert [s.place_id for s in result.days[0].stops] == ["late"]
    assert ("shut", "closed") in [(d.place_id, d.reason) for d in result.dropped]


def test_deterministic() -> None:
    cands = [place(f"p{i}", 150 * i, value=50) for i in range(8)]
    assert run(trip(MON, TUE), hotel(), cands) == run(trip(MON, TUE), hotel(), cands)


def test_never_raises_on_awkward_input() -> None:
    h = hotel()
    run(trip(MON), h, [])
    run(trip(MON, start="21:59", end="22:00"), h, [place("a", 100)])
    island = place("island", 400)
    blocked = straight_line_matrix(h, island, blocked=frozenset({frozenset({"hotel", "island"})}))
    result = run(trip(MON), h, [island], blocked)
    assert result.dropped[0].reason == "unreachable"
