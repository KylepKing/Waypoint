"""Degradation the harness handles without failing: OSRM down (estimated walking times) and a
tight time budget (stages skipped). Invented city, scripted model; no real model calls."""

import json
from collections.abc import Sequence
from datetime import date
from typing import Any

import psycopg

from backend.harness.orchestrator import plan_request
from backend.pipeline.matrix import OsrmUnavailable
from backend.retrieval.candidates import estimate_walking_seconds
from backend.retrieval.queries import PlaceHit
from backend.retrieval.repository import PlaceRepository
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, REQUEST, search
from tests.integration.test_place_repository import TopicEmbedder

AGENT_PLANS = [
    as_json(PARSED),
    tools(search("jazz", "venue"), search("history", "attraction")),
    tools(search("food", "restaurant"), search("quiet", "hotel")),
    tools(("solve_itinerary", {})),
    text("Done."),
    text("Here is your trip."),
]


def osrm_down(ids: Sequence[str]) -> None:
    raise OsrmUnavailable("OSRM failing; skipped while its circuit breaker is open")


def plan(conn: psycopg.Connection[Any], llm: FakeLLM, ensure: Any, **kw: Any) -> Any:
    repo = PlaceRepository(conn, TopicEmbedder())
    return plan_request(REQUEST, llm, repo, ensure, today=date(2031, 6, 1), **kw)


def test_osrm_down_plans_with_estimated_walking_times(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    llm = FakeLLM(list(AGENT_PLANS))
    outcome = plan(conn, llm, osrm_down)
    assert (outcome.status, outcome.mode) == ("planned", "degraded")
    assert outcome.fallbacks == ["travel_times"]
    assert outcome.failure_reason.startswith("the routing service is unavailable")
    assert city["Blue Note Cellar"] in {s.place_id for d in outcome.result.days for s in d.stops}
    facts = json.loads(llm.sent[-1]["messages"][1]["content"])
    assert (facts["walking_times"], facts["walking_times_why"]) == (
        "estimated",
        "routing_unavailable",
    )
    assert outcome.walking_times == "estimated"
    # nothing estimated was stored as a real walking time
    stored = conn.execute("SELECT count(*) FROM travel_times").fetchone()
    assert stored == (0,)


def test_estimates_follow_distance() -> None:
    def hit(pid: str, north_m: float) -> PlaceHit:
        return PlaceHit(
            pid, pid, "venue", 10.0 + north_m / 111_195, 20.0, None, None, None, 60, 90, None
        )

    seconds = estimate_walking_seconds([hit("a", 0), hit("b", 800)])
    # 800 m straight, x1.3 for streets, at 80 m a minute: 13 minutes
    assert seconds[("a", "b")] == seconds[("b", "a")] == 780


def test_a_tight_time_budget_skips_the_agent_and_the_explanation_call(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # 30 s is under the 60 s reserve, and under one LLM timeout: only the parse call is made.
    from tests.integration.test_solver_input import straight_line_times

    llm = FakeLLM([as_json(PARSED)])
    outcome = plan(conn, llm, straight_line_times(conn), time_budget_seconds=30)
    assert (outcome.status, outcome.mode) == ("planned", "degraded")
    assert outcome.fallbacks == ["agent", "explanation"]
    assert outcome.failure_reason == "no time left for the agent loop"
    assert [c.purpose for c in outcome.ledger.calls] == ["parse"]
    assert outcome.explanation.startswith("Your 2-night plan is ready")
    assert any(e[1].startswith("explanation skipped") for e in outcome.events)


def test_the_agent_gets_what_is_left_after_the_reserve(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    from tests.integration.test_solver_input import straight_line_times

    clock = [0.0]

    def slow_turn(topic: str) -> Any:
        def turn(messages: Any) -> Any:
            clock[0] += 40  # each agent turn takes 40 s
            return tools(search(topic, "venue"))

        return turn

    # 130 s budget - 60 s reserve = 70 s for the agent, under its own 90 s cap: turns start at
    # 0 s and 40 s, and at 80 s it is out of time (the cap alone would have allowed a third).
    # 50 s are left then, less than one LLM timeout, so the explanation is the template.
    llm = FakeLLM([as_json(PARSED), slow_turn("jazz"), slow_turn("history")])
    outcome = plan(
        conn, llm, straight_line_times(conn), time_budget_seconds=130, now=lambda: clock[0]
    )
    assert (outcome.loop.stop_reason, outcome.loop.iterations) == ("wall_clock", 2)
    assert outcome.fallbacks == ["agent", "explanation"]
    assert outcome.status == "planned"
