"""The harness end to end on an invented city, with a scripted model: request -> parse -> agent
searches -> solve -> explanation. Real database, solver and checker; no real model calls."""

from datetime import date
from typing import Any

import psycopg
import pytest

from backend.harness.orchestrator import plan_request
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
    "budget_usd": None,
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
        "parse": "parse@v1",
        "agent": "agent@v1",
        "explain": "explain@v2",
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
    assert any(stage == "degraded" for stage, _ in outcome.events)
    assert city["Blue Note Cellar"] in {s.place_id for d in outcome.result.days for s in d.stops}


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
