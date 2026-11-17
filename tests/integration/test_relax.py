"""The ladder's middle rungs on an invented city, with a scripted model: an infeasible plan relaxed
until it fits, a thin pool widened, and a nearby search that widens its radius. Real database and
solver; no real model calls."""

import json
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg

from backend.harness.constraints import TripConstraints
from backend.harness.orchestrator import plan_request
from backend.harness.tools import TripState, search_places
from backend.money import Money
from backend.rates import RateTable
from backend.retrieval.repository import PlaceRepository
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, REQUEST, search
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import THU, WED, straight_line_times


def hotels(quiet: bool) -> tuple[str, dict[str, Any]]:
    name, args = search("hotel", "hotel")
    return name, {**args, "quiet": quiet}


def agent_plans(parsed: dict[str, Any], *, quiet_hotels: bool = False) -> FakeLLM:
    """The agent searches, solves once and stops; the explanation is the last reply."""
    return FakeLLM(
        [
            as_json(parsed),
            tools(search("jazz", "venue"), search("history", "attraction")),
            tools(search("food", "restaurant"), hotels(quiet_hotels)),
            tools(("solve_itinerary", {})),
            text("Done."),
            text("Here is your trip."),
        ]
    )


def plan(conn: psycopg.Connection[Any], llm: FakeLLM) -> Any:
    repo = PlaceRepository(conn, TopicEmbedder())
    return plan_request(
        REQUEST, llm, repo, straight_line_times(conn), today=date(2031, 6, 1), max_cost_usd=1.0
    )


def explained_facts(llm: FakeLLM) -> dict[str, Any]:
    facts: dict[str, Any] = json.loads(llm.sent[-1]["messages"][1]["content"])
    return facts


def price(conn: psycopg.Connection[Any], place_id: str, cents: int) -> None:
    conn.execute("UPDATE places SET price_minor = %s WHERE id = %s", (cents, place_id))


def test_a_must_include_place_closed_on_the_trip_is_planned_without(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # One night on Thursday, when the museum has a dated closure.
    parsed = {**PARSED, "start_date": str(THU), "nights": 1, "must_include": ["Old Harbour Museum"]}
    llm = agent_plans(parsed)
    outcome = plan(conn, llm)
    assert (outcome.status, outcome.mode) == ("planned", "full")
    assert outcome.relaxed == [
        "planned without Old Harbour Museum (closed on every day of the trip)"
    ]
    assert ("solved", f"relaxed: {outcome.relaxed[0]}") in outcome.events
    assert outcome.fallbacks == ["relaxed"]
    visited = {s.place_id for d in outcome.result.days for s in d.stops}
    assert city["Old Harbour Museum"] not in visited and city["Blue Note Cellar"] in visited
    assert explained_facts(llm)["relaxed_to_fit"] == outcome.relaxed


def test_over_budget_looks_beyond_the_lodging_preferences(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # The only quiet hotel costs $300 a night; the other one fits a $100 budget.
    price(conn, city["Lakeside Inn"], 30_000)
    price(conn, city["Far Hotel"], 5_000)
    conn.execute(
        "INSERT INTO place_aspects (place_id, aspect, score, source) VALUES (%s, 'noise', 0.9,"
        " 'computed')",
        (city["Lakeside Inn"],),
    )
    parsed = {
        **PARSED,
        "nights": 1,
        "budget_amount": 100,
        "budget_currency": None,
        "lodging_prefs": ["quiet"],
        "must_include": [],
    }
    outcome = plan(conn, agent_plans(parsed, quiet_hotels=True))
    assert (outcome.status, outcome.mode) == ("planned", "full")
    assert outcome.relaxed == [
        "looked beyond your lodging preferences (quiet) for a hotel in budget"
    ]
    assert outcome.result.hotel_id == city["Far Hotel"]


def test_over_budget_leaves_out_the_priciest_must_include_place(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # $50 hotel + $80 club > $100. No other hotel to find, so the club goes.
    price(conn, city["Lakeside Inn"], 30_000)
    price(conn, city["Far Hotel"], 5_000)
    price(conn, city["Blue Note Cellar"], 8_000)
    parsed = {**PARSED, "nights": 1, "budget_amount": 100, "budget_currency": None}
    outcome = plan(conn, agent_plans(parsed))
    assert (outcome.status, outcome.mode) == ("planned", "full")
    assert outcome.relaxed == [
        "left out Blue Note Cellar, whose $80.00 entry didn't fit the budget"
    ]
    visited = {s.place_id for d in outcome.result.days for s in d.stops}
    assert city["Blue Note Cellar"] not in visited


def test_the_budget_itself_is_never_relaxed(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    price(conn, city["Lakeside Inn"], 30_000)
    price(conn, city["Far Hotel"], 5_000)
    llm = agent_plans(
        {**PARSED, "nights": 1, "budget_amount": 10, "budget_currency": None, "must_include": []}
    )
    llm.replies[-1] = text("")  # an empty explanation falls back to the template
    outcome = plan(conn, llm)
    assert outcome.status == "infeasible" and outcome.relaxed == []
    assert outcome.result.binding_constraint.startswith("budget:")
    assert outcome.explanation.startswith("No plan fits as asked: budget:")


def test_a_thin_pool_is_widened_once_then_degraded(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # Every place to visit is one the traveler wants skipped, so no search can help.
    parsed = {
        **PARSED,
        "must_include": [],
        "must_avoid": ["Blue Note Cellar", "Old Harbour Museum", "Gumbo Kitchen"],
    }
    outcome = plan(conn, agent_plans(parsed))
    assert outcome.status == "planned" and outcome.mode == "degraded"
    assert (
        outcome.failure_reason == "only 0 places to visit and 2 hotels found, even searching widely"
    )
    assert (
        "retrieved",
        "only 0 places to visit and 2 hotels; widening the search",
    ) in outcome.events


def test_a_nearby_search_with_too_little_widens_its_radius_once(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    repo = PlaceRepository(conn, TopicEmbedder())
    constraints = TripConstraints(city="Lakeside", start_date=WED, nights=1)
    state = TripState("lakeside", constraints, repo, straight_line_times(conn))
    state.add(repo.find_by_name("lakeside", "Lakeside Inn"))
    args = {
        "query": "jazz",
        "categories": ["venue"],
        "near_place_id": city["Lakeside Inn"],
        "quiet": False,
        "walkable": False,
        "limit": 5,
    }
    # The club is 300 m from the inn: nothing within 200 m, so the radius doubles to 400.
    widened = search_places(state, {**args, "radius_m": 200})
    assert (widened["radius_m"], widened["widened"]) == (400, True)
    assert [r["name"] for r in widened["results"]] == ["Blue Note Cellar"]
    # Only once: still nothing at 100 m -> 200 m.
    assert search_places(state, {**args, "radius_m": 100})["results"] == []
    # As many as asked for: left alone.
    assert "widened" not in search_places(state, {**args, "radius_m": 1000, "limit": 1})


def plan_for(conn: psycopg.Connection[Any], llm: FakeLLM, **kw: Any) -> Any:
    repo = PlaceRepository(conn, TopicEmbedder())
    return plan_request(REQUEST, llm, repo, straight_line_times(conn), today=date(2031, 6, 1), **kw)


def test_a_budget_without_a_currency_is_in_the_destinations_and_applied(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = agent_plans({**PARSED, "budget_amount": 900, "budget_currency": None})
    outcome = plan_for(conn, llm)
    assert outcome.constraints.budget == Money(90_000, "USD")  # Lakeside's currency
    assert (outcome.mode, outcome.fallbacks) == ("full", [])
    facts = explained_facts(llm)
    assert facts["budget_applied"] is True


def test_a_budget_without_a_currency_is_in_the_travelers_own_when_known(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = agent_plans({**PARSED, "budget_amount": 900, "budget_currency": None})
    outcome = plan_for(conn, llm, home_currency="EUR")
    assert outcome.constraints.budget == Money(90_000, "EUR")
    assert outcome.home_currency == "EUR"


def test_a_budget_in_another_currency_is_left_out_and_the_plan_degraded(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # Until exchange rates exist (decision 9.2), yen can't be compared with Lakeside's dollars.
    price(conn, city["Lakeside Inn"], 30_000)
    llm = agent_plans({**PARSED, "budget_amount": 1000, "budget_currency": "JPY"})
    outcome = plan_for(conn, llm)
    assert (outcome.status, outcome.mode, outcome.fallbacks) == (
        "planned",
        "degraded",
        ["currency"],
    )
    assert "budget is in JPY but prices here are in USD" in outcome.failure_reason
    assert outcome.result.binding_constraint is None  # ¥1,000 would never cover $300 a night
    assert explained_facts(llm)["budget_applied"] is False


def test_with_rates_a_budget_in_another_currency_is_applied_to_converted_prices(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # $300 a night at 150 yen to the dollar is ¥45,000: a ¥10,000 budget can't cover it.
    price(conn, city["Lakeside Inn"], 30_000)
    price(conn, city["Far Hotel"], 30_000)
    rates = RateTable(date(2031, 5, 31), {"USD": Decimal(1), "JPY": Decimal(150)})
    llm = agent_plans({**PARSED, "nights": 1, "budget_amount": 10_000, "budget_currency": "JPY"})
    outcome = plan_for(conn, llm, rates=rates)
    assert "currency" not in outcome.fallbacks
    assert outcome.fx_rate_date == date(2031, 5, 31)
    assert outcome.status == "infeasible"
    assert outcome.result.binding_constraint.startswith("budget: ¥35,000 short")
    assert explained_facts(llm)["prices_converted_at_rates_of"] == "2031-05-31"
