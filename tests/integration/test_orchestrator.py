"""The harness end to end on an invented city, with a scripted model: request -> parse -> agent
searches -> solve -> explanation. Real database, solver and checker; no real model calls."""

from datetime import date
from typing import Any

import psycopg
import pytest

from backend.config import get_settings
from backend.harness.orchestrator import BASIC_NOTICE, plan_request
from backend.llm.gateway import LLMUnavailable
from backend.retrieval.repository import PlaceRepository
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import WED, straight_line_times

REQUEST = "Two days in Lakeside from June 4, jazz and history, good food, and Blue Note Cellar"
PARSED = {
    "status": "ok",
    "question": "",
    "city": "Lakeside",
    "start_date": str(WED),
    "nights": 2,
    "travelers": 1,
    "budget_amount": None,
    "budget_currency": None,
    "interests": ["jazz", "history", "food"],
    "lodging_prefs": [],
    "day_start": "09:00",
    "day_end": "22:00",
    "must_include": ["Blue Note Cellar"],
    "must_avoid": [],
}


def search(query: str, *categories: str) -> tuple[str, dict[str, Any]]:
    return (
        "search_places",
        {
            "query": query,
            "categories": list(categories),
            "near_place_id": None,
            "radius_m": None,
            "quiet": False,
            "walkable": False,
            "limit": 10,
        },
    )


def plan(conn: psycopg.Connection[Any], llm: FakeLLM, request: str = REQUEST) -> Any:
    repo = PlaceRepository(conn, TopicEmbedder())
    return plan_request(
        request, llm, repo, straight_line_times(conn), today=date(2031, 6, 1), max_cost_usd=1.0
    )


def test_request_to_explained_itinerary(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = FakeLLM(
        [
            as_json(PARSED),
            tools(search("jazz", "venue"), search("history", "attraction")),
            tools(search("food", "restaurant"), search("quiet", "hotel")),
            tools(("solve_itinerary", {})),
            text("The itinerary is ready."),
            text("Two days of jazz and history, with Blue Note Cellar as you asked."),
        ]
    )
    outcome = plan(conn, llm)
    assert outcome.status == "planned" and outcome.mode == "full"
    assert outcome.loop.stop_reason == "done"
    assert outcome.explanation.startswith("Two days of jazz")
    assert [e[0] for e in outcome.events] == ["parsed", "retrieved", "solved", "rendered"]
    assert outcome.prompt_versions == {
        "parse": "parse@v6",
        "agent": "agent@v1",
        "explain": "explain@v9",
        "basic": "basic@v1",
    }
    # 6 calls, each charged $0.01 by the fake
    assert [c.purpose for c in outcome.ledger.calls] == [
        "parse",
        "agent",
        "agent",
        "agent",
        "agent",
        "explain",
    ]
    assert outcome.ledger.cost_usd == pytest.approx(0.06)

    result = outcome.result
    visited = {s.place_id for d in result.days for s in d.stops}
    assert city["Blue Note Cellar"] in visited  # the named place, resolved and required
    assert result.hotel_id in (city["Lakeside Inn"], city["Far Hotel"])
    explained = llm.sent[-1]["messages"][1]["content"]
    assert "Blue Note Cellar" in explained and "matched: jazz" in explained


def test_agent_failure_falls_back_to_a_deterministic_plan(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    def down(messages: Any) -> Any:
        raise LLMUnavailable("provider down")

    llm = FakeLLM([as_json(PARSED), down, text("Here is your plan.")])
    outcome = plan(conn, llm)
    assert outcome.status == "planned" and outcome.mode == "degraded"
    assert outcome.failure_reason == "agent loop failed: provider down"
    assert outcome.fallbacks == ["agent"]
    assert any(stage == "degraded" for stage, _ in outcome.events)
    assert city["Blue Note Cellar"] in {s.place_id for d in outcome.result.days for s in d.stops}


def down(messages: Any) -> Any:
    raise LLMUnavailable("provider down")


BASIC_PLAN = "Day 1\nMorning: the harbour museum.\nEvening: a live jazz club."


def test_model_down_at_parse_gives_a_basic_itinerary(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = FakeLLM([down, text(BASIC_PLAN)])
    outcome = plan(conn, llm)
    assert (outcome.status, outcome.mode) == ("planned", "basic")
    assert outcome.failure_reason == "parse failed: provider down"
    assert outcome.fallbacks == ["basic"]
    assert outcome.explanation == f"{BASIC_NOTICE}\n\n{BASIC_PLAN}"
    assert outcome.result is None and outcome.city is None
    # one call, on the cheap model, sent the raw request and nothing retrieved
    assert llm.sent[-1]["model"] == get_settings().llm_model_cheap
    assert llm.sent[-1]["messages"][1]["content"] == REQUEST
    assert [c.purpose for c in outcome.ledger.calls] == ["basic"]
    assert outcome.prompt_versions["basic"] == "basic@v1"


def test_model_down_for_the_basic_call_too_fails_the_trip(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    outcome = plan(conn, FakeLLM([down, down]))
    assert outcome.status == "failed" and outcome.explanation is None
    assert outcome.events[-1] == ("degraded", "basic itinerary failed too: provider down")


def test_spent_budget_fails_without_a_basic_call(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = FakeLLM([as_json(PARSED)])
    repo = PlaceRepository(conn, TopicEmbedder())
    outcome = plan_request(
        REQUEST, llm, repo, straight_line_times(conn), today=date(2031, 6, 1), max_cost_usd=0.0
    )
    assert outcome.status == "failed" and llm.sent == []


class BrokenSearch(PlaceRepository):
    """The database goes away once retrieval starts."""

    def search(self, query: Any) -> Any:
        raise psycopg.OperationalError("server closed the connection unexpectedly")


def test_database_failure_mid_plan_gives_a_basic_itinerary(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # Nothing named to look up, so the first search is the deterministic retrieval after the
    # agent gives up without a plan.
    parsed = {**PARSED, "must_include": []}
    llm = FakeLLM([as_json(parsed), text("I couldn't search."), text(BASIC_PLAN)])
    repo = BrokenSearch(conn, TopicEmbedder())
    outcome = plan_request(
        REQUEST, llm, repo, straight_line_times(conn), today=date(2031, 6, 1), max_cost_usd=1.0
    )
    assert (outcome.status, outcome.mode) == ("planned", "basic")
    assert outcome.failure_reason == "database failed: server closed the connection unexpectedly"
    assert outcome.constraints is not None and outcome.constraints.city == "Lakeside"
    assert outcome.explanation is not None and outcome.explanation.startswith(BASIC_NOTICE)
    assert [c.purpose for c in outcome.ledger.calls] == ["parse", "agent", "basic"]


def test_clarifying_question_ends_the_trip_early(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = FakeLLM([as_json({**PARSED, "status": "clarify", "question": "When are you going?"})])
    outcome = plan(conn, llm, "somewhere with jazz")
    assert (outcome.status, outcome.question) == ("clarify", "When are you going?")
    assert len(llm.sent) == 1


def test_city_without_data(conn: psycopg.Connection[Any], city: dict[str, str]) -> None:
    llm = FakeLLM([as_json({**PARSED, "city": "Atlantis"})])
    outcome = plan(conn, llm)
    assert outcome.status == "unsupported_city" and len(llm.sent) == 1


def test_lookups_by_name(conn: psycopg.Connection[Any], city: dict[str, str]) -> None:
    repo = PlaceRepository(conn, TopicEmbedder())
    assert repo.city_slug("lakeside") == "lakeside" and repo.city_slug("Lake Side") is None
    (hit,) = repo.find_by_name("lakeside", "the blue note cellar", limit=1)
    assert hit.id == city["Blue Note Cellar"]
    assert repo.find_by_name("lakeside", "Nowhere Hall") == []


def test_named_places_resolve_by_spelling_then_by_meaning(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    from backend.harness.orchestrator import resolve_place

    repo = PlaceRepository(conn, TopicEmbedder())
    spelled = resolve_place(repo, "lakeside", "blue note cellar")
    assert spelled is not None and spelled.id == city["Blue Note Cellar"]
    # No name like it, but the meaning is unambiguous: the one history place.
    by_meaning = resolve_place(repo, "lakeside", "that history place")
    assert by_meaning is not None and by_meaning.id == city["Old Harbour Museum"]
    # Means nothing in particular: no confident match, so not resolved.
    assert resolve_place(repo, "lakeside", "somewhere nice") is None


def test_without_the_agent_the_deterministic_retrieval_is_the_plan(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    """Decision 13, finding 1: no agent calls at all, and the plan is full, not degraded."""
    llm = FakeLLM([as_json(PARSED), text("Jazz and history, with Blue Note Cellar.")])
    repo = PlaceRepository(conn, TopicEmbedder())
    outcome = plan_request(
        REQUEST,
        llm,
        repo,
        straight_line_times(conn),
        today=date(2031, 6, 1),
        max_cost_usd=1.0,
        use_agent=False,
    )
    assert outcome.status == "planned" and outcome.mode == "full"
    assert [c.purpose for c in outcome.ledger.calls] == ["parse", "explain"]
    assert ("retrieved", "one search per interest, plus food and lodging") in outcome.events
    assert outcome.result is not None
    visited = {s.place_id for d in outcome.result.days for s in d.stops}
    assert city["Blue Note Cellar"] in visited
