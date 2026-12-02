"""Multi-city trips end to end (decision 13), on two invented cities about 150 km apart, with a
scripted model: each leg planned through the one-city steps, a transfer between them that starts
the second city's first day later, one plan joined from both, and one explanation. Plus the
suggestion stop: open slots end the trip at "suggest" without building anything."""

from datetime import date
from typing import Any

import psycopg
import pytest

from backend.harness.constraints import TripConstraints
from backend.harness.orchestrator import plan_request
from backend.llm.gateway import Ledger
from backend.retrieval.repository import PlaceRepository
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import search
from tests.integration.test_place_repository import TopicEmbedder, add_place, vector
from tests.integration.test_solver_input import THU, WED, make_lakeside, straight_line_times

HILLSIDE_NORTH_M = 150_000

PARSED: dict[str, Any] = {
    "status": "ok",
    "question": "",
    "legs": [
        {
            "city": "Lakeside",
            "region": None,
            "country": None,
            "nights": 1,
            "must_include": [],
            "must_avoid": [],
        },
        {
            "city": "Hillside",
            "region": None,
            "country": None,
            "nights": 1,
            "must_include": [],
            "must_avoid": [],
        },
    ],
    "open_slots": None,
    "start_date": str(WED),
    "nights": 2,
    "travelers": 2,
    "budget_amount": 400,
    "budget_currency": "USD",
    "interests": ["jazz", "history", "food"],
    "lodging_prefs": [],
    "day_start": "09:00",
    "day_end": "22:00",
}


@pytest.fixture
def two_cities(conn: psycopg.Connection[Any]) -> dict[str, str]:
    ids = make_lakeside(conn)
    with conn.cursor() as cur:
        city_id = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
            " VALUES ('hillside', 'Hillside', 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        n = HILLSIDE_NORTH_M
        hill = {
            "Ridge Jazz Bar": add_place(
                cur, city_id, "Ridge Jazz Bar", "venue", n + 300, vector(jazz=1)
            ),
            "Hill Fort": add_place(
                cur, city_id, "Hill Fort", "attraction", n + 500, vector(history=1)
            ),
            "Summit Diner": add_place(
                cur, city_id, "Summit Diner", "restaurant", n + 200, vector(food=1)
            ),
            "Hill Lodge": add_place(
                cur, city_id, "Hill Lodge", "hotel", n, vector(quiet=1), hours=False
            ),
        }
        for name in ("Ridge Jazz Bar", "Hill Fort", "Summit Diner"):
            cur.execute("DELETE FROM opening_hours WHERE place_id = %s", (hill[name],))
            for weekday in range(7):
                cur.execute(
                    "INSERT INTO opening_hours (place_id, weekday, opens, closes)"
                    " VALUES (%s, %s, '09:00', '23:00')",
                    (hill[name], weekday),
                )
    return {**ids, **hill}


def leg_script() -> list[Any]:
    return [
        tools(search("jazz", "venue"), search("history", "attraction")),
        tools(search("food", "restaurant"), search("quiet", "hotel")),
        tools(("solve_itinerary", {})),
        text("The itinerary is ready."),
    ]


def test_two_cities_are_planned_leg_by_leg_and_joined(
    conn: psycopg.Connection[Any], two_cities: dict[str, str]
) -> None:
    llm = FakeLLM(
        [as_json(PARSED), *leg_script(), *leg_script(), text("Lakeside, then Hillside by bus.")]
    )
    grown: list[int] = []
    outcome = plan_request(
        "A night in Lakeside then a night in Hillside from June 4, two of us, $400",
        llm,
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        max_cost_usd=1.0,
        month_left_usd=10.0,
        on_legs=grown.append,
    )
    assert outcome.status == "planned", outcome.events
    assert [leg.city for leg in outcome.legs] == ["lakeside", "hillside"]
    assert [leg.start_date for leg in outcome.legs] == [WED, THU]
    assert grown == [2]  # the job's time limit grew for the second leg
    assert outcome.ledger.cap_usd == pytest.approx(0.6 * 2 + 0.3)  # the per-leg cap

    # One transfer, on Hillside's first day; that day starts once the traveler has arrived.
    (transfer,) = outcome.transfers
    assert (transfer.from_name, transfer.to_name, transfer.date) == ("Lakeside", "Hillside", THU)
    assert transfer.estimate.mode in ("bus", "rail")
    assert outcome.result is not None
    days = {d.date: d for d in outcome.result.days}
    assert days[WED].hotel_id == two_cities["Lakeside Inn"]
    assert days[THU].hotel_id == two_cities["Hill Lodge"]
    arrival = transfer.estimate.arrive.hour * 60 + transfer.estimate.arrive.minute
    assert all(s.arrival >= arrival + 60 for s in days[THU].stops)

    # The budget: transfers first (two travelers), the rest shared by nights.
    assert outcome.legs[0].budget is not None and outcome.legs[0].budget.currency == "USD"
    assert transfer.price is not None
    assert outcome.legs[0].budget.minor <= (40000 - 2 * transfer.price.minor) // 2 + 1
    assert outcome.legs[1].budget is not None  # with prices unknown, equal shares by nights
    assert outcome.legs[1].budget.minor == outcome.legs[0].budget.minor

    assert outcome.explanation == "Lakeside, then Hillside by bus."
    assert outcome.prompt_versions["explain_trip"] == "explain_trip@v2"
    stages = [e for e in outcome.events if e[0] in ("transfers", "solved")]
    assert any(d.startswith("Lakeside → Hillside") for _, d in stages)
    assert any(d.startswith("Hillside: ") for s, d in outcome.events if s == "solved")


def test_open_slots_stop_at_suggestions_without_building(
    conn: psycopg.Connection[Any], two_cities: dict[str, str]
) -> None:
    parsed = {
        **PARSED,
        "legs": [{**PARSED["legs"][0], "nights": None}],
        "open_slots": {"min": 1, "max": 2},
        "nights": 4,
    }
    asked: list[TripConstraints] = []

    def suggest(c: TripConstraints, ledger: Ledger) -> list[Any]:
        asked.append(c)
        return ["Hillside"]  # stands in for backend.suggestions.score.Suggestion

    outcome = plan_request(
        "Lakeside and one or two more, 4 nights from June 4",
        FakeLLM([as_json(parsed)]),
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        suggest=suggest,
    )
    assert outcome.status == "suggest"
    assert outcome.suggestions == ["Hillside"]
    assert asked[0].open_slots is not None and asked[0].open_slots.max == 2
    assert outcome.result is None and outcome.city is None  # nothing resolved or built
    assert [e[0] for e in outcome.events] == ["parsed", "suggested"]


def test_a_one_city_trip_still_has_one_leg(
    conn: psycopg.Connection[Any], two_cities: dict[str, str]
) -> None:
    one = {**PARSED, "legs": [{**PARSED["legs"][0], "nights": 2}]}
    outcome = plan_request(
        "Two nights in Lakeside from June 4",
        FakeLLM([as_json(one), *leg_script(), text("Two days in Lakeside.")]),
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        max_cost_usd=1.0,
        month_left_usd=10.0,
    )
    assert outcome.status == "planned" and outcome.transfers == []
    assert [(leg.sequence, leg.city, leg.nights) for leg in outcome.legs] == [(1, "lakeside", 2)]
    assert outcome.ledger.cap_usd == 1.0  # the one-city cap is untouched
    assert "explain_trip" not in outcome.prompt_versions


def test_with_nothing_to_suggest_the_named_city_takes_the_whole_trip(
    conn: psycopg.Connection[Any],
    two_cities: dict[str, str],
) -> None:
    """ "A night in Lakeside plus one more", two nights in all, and nothing to suggest: two
    nights in Lakeside, not a failure (the nights given didn't fill the trip)."""
    parsed = {**PARSED, "legs": [PARSED["legs"][0]], "open_slots": {"min": 1, "max": 1}}
    outcome = plan_request(
        "A night in Lakeside plus one more city, two nights from June 4",
        FakeLLM([as_json(parsed), *leg_script(), text("Two days in Lakeside.")]),
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        max_cost_usd=1.0,
        suggest=lambda c, ledger: [],
    )
    assert outcome.status == "planned", outcome.events
    assert [(leg.city, leg.nights) for leg in outcome.legs] == [("lakeside", 2)]
