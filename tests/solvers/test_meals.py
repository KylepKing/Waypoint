"""Meal slots: a place to eat is visited only inside a meal slot, at most one per slot per day."""

import pytest

from backend.solvers import greedy, itinerary
from backend.solvers.itinerary import SolveOptions
from backend.solvers.models import DEFAULT_MEALS, Candidate, MealSlot, SolveResult, TripSpec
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

FAST = SolveOptions(time_limit_seconds=2, search="greedy")
# These tests were written for two slots; breakfast, the third, has its own test below.
LUNCH_DINNER = DEFAULT_MEALS[1:]
LUNCH, DINNER = 11 * 60 + 30, 17 * 60 + 30


def both_solvers(spec: TripSpec, cands: list[Candidate]) -> list[SolveResult]:
    h = hotel()
    matrix = straight_line_matrix(h, *cands)
    results = [
        itinerary.solve(spec, h, cands, matrix, FAST),
        greedy.solve(spec, h, cands, matrix),
    ]
    for result in results:
        assert_valid(result, spec, cands, matrix)  # includes the slot rules
    return results


def meals_on(result: SolveResult) -> list[tuple[str, str | None]]:
    return [(s.place_id, s.meal) for d in result.days for s in d.stops if s.meal]


def test_at_most_one_lunch_and_one_dinner_a_day() -> None:
    # The Friday-evening problem: four highly rated restaurants, nothing else, one day.
    cands = [place(f"r{i}", 100 * i, visit=60, value=100, meal=True) for i in range(4)]
    for result in both_solvers(trip(MON, meals=LUNCH_DINNER), cands):
        assert sorted(str(slot) for _, slot in meals_on(result)) == ["dinner", "lunch"]
        assert sum(d.reason == "no_room" for d in result.dropped) == 2


def test_meals_spread_over_the_days() -> None:
    cands = [place(f"r{i}", 100 * i, visit=60, value=100, meal=True) for i in range(4)]
    for result in both_solvers(trip(MON, TUE, meals=LUNCH_DINNER), cands):
        assert len(meals_on(result)) == 4  # lunch and dinner, both days


def test_meal_is_timed_inside_its_slot() -> None:
    cands = [place("cafe", 200, visit=45, meal=True)]
    for result in both_solvers(trip(MON, meals=LUNCH_DINNER), cands):
        (stop,) = result.days[0].stops
        assert stop.meal in ("lunch", "dinner")
        assert stop.arrival >= (LUNCH if stop.meal == "lunch" else DINNER)


def test_restaurant_open_only_between_meals_is_no_room() -> None:
    afternoon = every_day(window("15:00", "17:00"))
    cands = [place("tea", 200, visit=45, meal=True, windows=afternoon)]
    for result in both_solvers(trip(MON, meals=LUNCH_DINNER), cands):
        assert [(d.place_id, d.reason) for d in result.dropped] == [("tea", "no_room")]


def test_dinner_only_restaurant_takes_the_dinner_slot() -> None:
    evening = every_day(window("18:00", "23:00"))
    cands = [place("bistro", 200, visit=90, meal=True, windows=evening)]
    for result in both_solvers(trip(MON, meals=LUNCH_DINNER), cands):
        assert meals_on(result) == [("bistro", "dinner")]


def test_lunch_and_dinner_happen_even_when_sights_score_higher() -> None:
    # The real-data failure: every museum outscored every restaurant, so lunch was skipped.
    sights = [place(f"s{i}", 120 * i, visit=60, value=100) for i in range(14)]
    eats = [place(f"e{i}", 120 * i + 40, visit=45, value=10, meal=True) for i in range(4)]
    for result in both_solvers(trip(MON, TUE, meals=LUNCH_DINNER), [*sights, *eats]):
        assert sorted(str(slot) for _, slot in meals_on(result)) == [
            "dinner",
            "dinner",
            "lunch",
            "lunch",
        ]


def test_meals_fit_around_sights_without_stealing_their_time() -> None:
    sights = [place(f"s{i}", 150 * i, visit=90, value=60) for i in range(5)]
    eats = [place(f"e{i}", 150 * i + 50, visit=60, value=60, meal=True) for i in range(3)]
    for result in both_solvers(trip(MON, meals=LUNCH_DINNER), [*sights, *eats]):
        assert len(meals_on(result)) == 2
        assert sum(1 for s in result.days[0].stops if s.meal is None) >= 4


def test_custom_slots_and_switching_the_rule_off() -> None:
    cands = [place(f"r{i}", 100 * i, visit=60, value=100, meal=True) for i in range(4)]
    brunch_only = (MealSlot("brunch", 10 * 60, 13 * 60),)
    for result in both_solvers(trip(MON, meals=brunch_only), cands):
        assert [slot for _, slot in meals_on(result)] == ["brunch"]
    for result in both_solvers(trip(MON, meals=()), cands):
        visited = [s for d in result.days for s in d.stops]
        assert len(visited) == 4 and all(s.meal is None for s in visited)


def test_must_include_restaurant_that_cannot_fit_a_slot_is_named() -> None:
    afternoon = every_day(window("15:00", "17:00"))
    cands = [place("tea", 200, visit=45, meal=True, must=True, windows=afternoon)]
    h = hotel()
    result = itinerary.solve(
        trip(MON, meals=LUNCH_DINNER), h, cands, straight_line_matrix(h, *cands), FAST
    )
    assert result.status == "infeasible"
    assert result.binding_constraint == (
        "must_include: Tea (doesn't fit any day's hours, meal times and travel)"
    )


def test_overlapping_slots_are_rejected() -> None:
    with pytest.raises(ValueError, match="overlap"):
        trip(MON, meals=(MealSlot("a", 600, 800), MealSlot("b", 700, 900)))


def test_a_day_holds_at_most_breakfast_lunch_and_dinner() -> None:
    cands = [place(f"r{i}", 100 * i, visit=45, value=100, meal=True) for i in range(6)]
    for result in both_solvers(trip(MON), cands):
        assert sorted(str(slot) for _, slot in meals_on(result)) == ["breakfast", "dinner", "lunch"]
