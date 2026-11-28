"""The waypoint evaluation arm on the invented city, with a scripted model: the harness's plan in
the evaluation's format, scored by the real checker, and how each kind of outcome is reported.
Real database and solver; no real model calls."""

from typing import Any

import psycopg

from backend.llm.gateway import LLMUnavailable
from backend.retrieval.repository import PlaceRepository
from eval.arms import PipelineDeps, WaypointArm
from eval.checker import check
from eval.dataset import EvalCase
from eval.reference import DbReference
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, search
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import WED, straight_line_times

CASE = EvalCase.model_validate(
    {
        "id": "lakeside-jazz",
        "difficulty": "easy",
        "snapshot_date": "2031-01-01",
        "request": "Two days in Lakeside from June 4: jazz, history, good food, Blue Note Cellar.",
        "trip": {
            "city": "lakeside",
            "start_date": str(WED),
            "nights": 2,
            "must_include": ["Blue Note Cellar"],
        },
    }
)
PLANNED = [
    as_json(PARSED),
    tools(search("jazz", "venue"), search("history", "attraction")),
    tools(search("food", "restaurant"), search("quiet", "hotel")),
    tools(("solve_itinerary", {})),
    text("Done."),
    text("Two days of jazz and history."),
]


def arm(conn: psycopg.Connection[Any], replies: list[Any]) -> tuple[WaypointArm, FakeLLM]:
    llm = FakeLLM(replies)
    repo = PlaceRepository(conn, TopicEmbedder())
    deps = PipelineDeps(llm, repo, straight_line_times(conn))
    return WaypointArm(deps=lambda: deps), llm


def test_the_pipeline_plan_scores_clean(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    waypoint, llm = arm(conn, list(PLANNED))
    output = waypoint.run(CASE)
    assert output.mode == "full" and output.fallbacks == ()
    assert (output.cost_usd, output.tokens) == (0.06, 720)  # six fake calls
    plan = output.plan
    assert plan is not None and plan.hotel is not None
    assert str(plan.hotel.place_id) in (city["Lakeside Inn"], city["Far Hotel"])
    stops = [s for d in plan.days for s in d.stops]
    assert [d.date for d in plan.days] == [WED, WED.replace(day=5)]
    assert all(s.place_id is not None for s in stops)  # the checker never has to guess a name
    assert "Blue Note Cellar" in {s.name for s in stops}
    # the arm told the model only what every arm is told: the request, city and dates
    assert "City: Lakeside. Plan these dates: 2031-06-04, 2031-06-05." in str(llm.sent[0])

    report = check(plan, CASE.trip, DbReference(conn))
    assert report.passed, report.violations


def test_degraded_runs_report_their_fallbacks(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    def down(messages: Any) -> Any:
        raise LLMUnavailable("provider down")

    waypoint, _ = arm(conn, [as_json(PARSED), down, down])
    output = waypoint.run(CASE)
    assert output.mode == "degraded" and output.plan is not None
    assert output.fallbacks == ("agent", "explanation")


def test_basic_mode_has_no_plan_to_score(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    def down(messages: Any) -> Any:
        raise LLMUnavailable("provider down")

    waypoint, _ = arm(conn, [down, text("Day 1: the harbour.")])
    output = waypoint.run(CASE)
    assert (output.mode, output.plan) == ("basic", None)
    assert output.reason == "parse failed: provider down" and output.fallbacks == ("basic",)


def test_an_infeasible_plan_is_a_refusal_with_its_reason(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    conn.execute("UPDATE places SET price_minor = 30000 WHERE category = 'hotel'")
    parsed = {**PARSED, "budget_amount": 50, "budget_currency": None, "must_include": []}
    waypoint, _ = arm(conn, [as_json(parsed), text("No."), text("It doesn't fit.")])
    output = waypoint.run(CASE)
    assert (output.mode, output.plan) == ("infeasible", None)
    assert output.reason is not None and output.reason.startswith("budget:")


def test_a_clarifying_question_is_reported_as_one(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    asked = {**PARSED, "status": "clarify", "question": "Which dates?"}
    waypoint, _ = arm(conn, [as_json(asked)])
    output = waypoint.run(CASE)
    # Not a plan, so a case expecting one fails; a case expecting a question passes.
    assert output.mode == "clarify" and output.reason == "Which dates?" and output.plan is None
