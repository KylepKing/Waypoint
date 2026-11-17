from backend.solvers import budget
from backend.solvers.budget import BudgetOption, Shortfall
from tests.solvers.fixtures import MON, TUE, hotel, place, trip


def ids(option: BudgetOption | int) -> set[str]:
    assert isinstance(option, BudgetOption)
    return {c.place_id for c in option.affordable}


def test_no_budget_keeps_everything() -> None:
    assert ids(budget.pack(trip(MON), hotel(price=10000), [place("a", price=5000)])) == {"a"}


def test_picks_the_most_valuable_set_that_fits() -> None:
    cands = [
        place("pricey", price=8000, value=90),
        place("mid1", price=4000, value=60),
        place("mid2", price=4000, value=60),
    ]
    option = budget.pack(trip(MON, budget=10000), hotel(price=2000), cands)
    assert ids(option) == {"mid1", "mid2"}  # 120 value for $80 beats 90 for $80
    assert isinstance(option, BudgetOption)
    assert [c.place_id for c in option.over_budget] == ["pricey"]
    assert option.cost_minor == 10000


def test_exact_to_the_cent() -> None:
    cands = [place("a", price=4999), place("b", price=5002)]
    assert ids(budget.pack(trip(MON, budget=10000), hotel(), cands)) == {"a"}  # both: 1 cent over


def test_travelers_and_nights_multiply() -> None:
    spec = trip(MON, TUE, budget=2 * 10000 + 2 * 3000, travelers=2)
    option = budget.pack(spec, hotel(price=10000), [place("tour", price=3000)])
    assert ids(option) == {"tour"}
    assert isinstance(option, BudgetOption) and option.cost_minor == spec.budget_minor


def test_must_include_and_free_stops_are_always_kept() -> None:
    cands = [
        place("must", price=9000, value=0, must=True),
        place("park"),
        place("x", price=2000, value=99),
    ]
    assert ids(budget.pack(trip(MON, budget=10000), hotel(), cands)) == {"must", "park"}


def test_shortfall_names_the_cheapest_hotel_and_the_gap() -> None:
    hotels = [hotel("ritz", price=50000), hotel("motel", price=9000)]
    spec = trip(MON, TUE, budget=20000)
    result = budget.options(spec, hotels, [place("must", price=5000, must=True)])
    assert isinstance(result, Shortfall)
    assert result.short_by_minor == 2 * 9000 + 5000 - 20000
    assert result.binding_constraint.startswith(
        "budget: $30.00 short for the nights at the cheapest hotel (Motel)"
    )


def test_options_leave_out_hotels_the_budget_cannot_cover() -> None:
    hotels = [hotel("ritz", price=50000), hotel("motel", price=9000)]
    result = budget.options(trip(MON, budget=20000), hotels, [])
    assert not isinstance(result, Shortfall)
    assert [o.hotel.place_id for o in result] == ["motel"]
