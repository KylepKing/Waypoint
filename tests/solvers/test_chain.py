import pytest

from backend.solvers import chain, itinerary
from backend.solvers.chain import ChainOptions
from backend.solvers.itinerary import SolveOptions
from tests.solvers.fixtures import MON, TUE, assert_valid, hotel, place, straight_line_matrix, trip

FAST = ChainOptions(
    routing=SolveOptions(time_limit_seconds=2, search="greedy"), tier2_budget_seconds=10
)


def test_full_chain_respects_budget_and_says_why_stops_were_left_out() -> None:
    hotels = [hotel("cheap", 500, price=10000), hotel("posh", 0, price=40000)]
    cands = [
        place("tour", 300, price=6000, value=90),
        place("museum", 600, price=2000, value=40),
        place("park", 200),
    ]
    spec = trip(MON, TUE, budget=25000)
    matrix = straight_line_matrix(*hotels, *cands)
    result = chain.plan_trip(spec, hotels, cands, matrix, FAST)
    assert result.status in ("optimal", "feasible")
    assert result.hotel_id == "cheap"  # two nights at posh alone are over budget
    assert result.cost_minor <= 25000
    assert ("tour", "over_budget") in [(d.place_id, d.reason) for d in result.dropped]
    assert_valid(result, spec, cands, matrix)


def test_unaffordable_trip_is_infeasible_with_the_shortfall() -> None:
    hotels = [hotel(price=30000)]
    result = chain.plan_trip(
        trip(MON, budget=10000), hotels, [place("a")], straight_line_matrix(*hotels), FAST
    )
    assert result.status == "infeasible" and result.days == ()
    assert result.binding_constraint is not None
    assert result.binding_constraint.startswith("budget: $200.00 short")


def test_routing_failure_falls_back_to_greedy(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("solver crashed")

    monkeypatch.setattr(itinerary, "solve", broken)
    hotels = [hotel()]
    cands = [place("a", 300), place("b", 500)]
    spec = trip(MON)
    matrix = straight_line_matrix(*hotels, *cands)
    result = chain.plan_trip(spec, hotels, cands, matrix, ChainOptions(tier2=False))
    assert result.solver == "greedy"
    assert {s.place_id for d in result.days for s in d.stops} == {"a", "b"}
    assert_valid(result, spec, cands, matrix)
