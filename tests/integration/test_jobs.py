"""The planning job on an invented city, with a scripted model: a queued trip -> a saved plan,
progress events, recorded spend, and every way it can end. Real database; no real model calls."""

import asyncio
import json
import time
import uuid
from contextlib import nullcontext
from datetime import date
from typing import Any

import psycopg
import pytest

from backend.harness.orchestrator import BASIC_NOTICE
from backend.jobs import store
from backend.jobs.app import EVENTS_CHANNEL, PLAN_TRIP, app
from backend.jobs.tasks import Planner, run_trip
from backend.llm.gateway import LLMUnavailable
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, REQUEST, search
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import straight_line_times

PLANNED = [
    as_json(PARSED),
    tools(search("jazz", "venue"), search("history", "attraction")),
    tools(search("food", "restaurant"), search("quiet", "hotel")),
    tools(("solve_itinerary", {})),
    text("The itinerary is ready."),
    text("Two days of jazz and history."),
]


def queue(conn: psycopg.Connection[Any], request: str = REQUEST, agent: bool = True) -> str:
    """A queued trip. Thorough planning (the agent loop) by default here, as these tests script the
    agent's replies; a trip saved without a choice plans standard (decision 13)."""
    row = conn.execute(
        "INSERT INTO trips (raw_request, use_agent) VALUES (%s, %s) RETURNING id::text",
        (request, agent),
    ).fetchone()
    assert row is not None
    return str(row[0])


def planner(conn: psycopg.Connection[Any], llm: FakeLLM, **overrides: Any) -> Planner:
    # One connection for everything, so the test's rollback undoes it all.
    settings: dict[str, Any] = {
        "status_connection": lambda: nullcontext(conn),
        "work_connection": lambda: nullcontext(conn),
        "llm": llm,
        "embedder": TopicEmbedder(),
        "ensure_travel_times": straight_line_times,
        "trip_budget_usd": 1.0,
        "monthly_budget_usd": 100.0,
        "timeout_seconds": 300.0,
        "today": lambda: date(2031, 6, 1),
    }
    return Planner(**{**settings, **overrides})


def trip(conn: psycopg.Connection[Any], trip_id: str) -> dict[str, Any]:
    cur = conn.execute(
        "SELECT status, outcome, mode, failure_reason, question, explanation, attempts,"
        " walking_times,"
        " city_id IS NOT NULL AS has_city, prompt_versions, fallbacks,"
        " finished_at IS NOT NULL AS finished"
        " FROM trips WHERE id = %s",
        (trip_id,),
    )
    row = cur.fetchone()
    assert row is not None and cur.description is not None
    return dict(zip([c.name for c in cur.description], row, strict=True))


def events(conn: psycopg.Connection[Any], trip_id: str) -> list[tuple[int, str]]:
    rows = conn.execute(
        "SELECT seq, event_type FROM trip_events WHERE trip_id = %s ORDER BY seq", (trip_id,)
    ).fetchall()
    return [(int(seq), str(kind)) for seq, kind in rows]


def spend(conn: psycopg.Connection[Any], trip_id: str) -> tuple[int, float]:
    row = conn.execute(
        "SELECT count(*), COALESCE(sum(cost_usd), 0)::float FROM llm_calls WHERE trip_id = %s",
        (trip_id,),
    ).fetchone()
    assert row is not None
    return int(row[0]), float(row[1])


async def test_queued_trip_to_saved_plan(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM(list(PLANNED))))

    saved = trip(conn, trip_id)
    assert (saved["status"], saved["outcome"], saved["mode"]) == ("done", "planned", "full")
    assert saved["has_city"] and saved["finished"] and saved["attempts"] == 1
    assert saved["explanation"] == "Two days of jazz and history."
    assert saved["prompt_versions"]["explain"] == "explain@v8"
    assert saved["walking_times"] == "real"
    assert events(conn, trip_id) == [
        (1, "parsed"),
        (2, "retrieved"),
        (3, "solved"),
        (4, "rendered"),
    ]
    assert spend(conn, trip_id) == pytest.approx((6, 0.06))

    stops = conn.execute(
        "SELECT p.name, s.sequence, s.arrival < s.departure FROM trip_stops s"
        " JOIN trip_days d ON d.id = s.day_id JOIN places p ON p.id = s.place_id"
        " WHERE d.trip_id = %s ORDER BY d.day_date, s.sequence",
        (trip_id,),
    ).fetchall()
    assert "Blue Note Cellar" in {name for name, _, _ in stops}
    assert all(ordered for _, _, ordered in stops)
    days = conn.execute(
        "SELECT count(*), count(hotel_place_id) FROM trip_days WHERE trip_id = %s", (trip_id,)
    ).fetchone()
    assert days == (2, 2)
    constraints = conn.execute(
        "SELECT nights, interests, must_include FROM trip_constraints WHERE trip_id = %s",
        (trip_id,),
    ).fetchone()
    assert constraints == (2, ["jazz", "history", "food"], ["Blue Note Cellar"])


async def test_clarifying_question_is_a_finished_trip(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    trip_id = queue(conn, "somewhere with jazz")
    llm = FakeLLM([as_json({**PARSED, "status": "clarify", "question": "When are you going?"})])
    await run_trip(trip_id, planner(conn, llm))
    saved = trip(conn, trip_id)
    assert (saved["status"], saved["outcome"]) == ("done", "clarify")
    assert saved["question"] == "When are you going?" and not saved["has_city"]
    assert events(conn, trip_id) == [(1, "parsed")]


def down(messages: Any) -> Any:
    raise LLMUnavailable("provider down")


async def test_model_down_from_the_start_gives_a_basic_itinerary(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM([down, text("Day 1: the harbour.")])))
    saved = trip(conn, trip_id)
    assert (saved["status"], saved["outcome"], saved["mode"]) == ("done", "planned", "basic")
    assert saved["failure_reason"] == "parse failed: provider down"
    assert saved["fallbacks"] == ["basic"]
    assert saved["explanation"] == f"{BASIC_NOTICE}\n\nDay 1: the harbour."
    assert not saved["has_city"]
    days = conn.execute("SELECT count(*) FROM trip_days WHERE trip_id = %s", (trip_id,)).fetchone()
    assert days == (0,)
    assert [kind for _, kind in events(conn, trip_id)] == ["parsed", "degraded", "rendered"]
    assert spend(conn, trip_id)[0] == 1  # the basic call; the failed parse cost nothing


async def test_model_down_for_good_fails_the_trip(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM([down, down])))
    saved = trip(conn, trip_id)
    assert saved["status"] == "failed"
    assert saved["failure_reason"] == "basic itinerary failed too: provider down"
    assert [kind for _, kind in events(conn, trip_id)] == [
        "parsed",
        "degraded",
        "degraded",
        "failed",
    ]


async def test_unexpected_error_fails_the_trip_and_keeps_its_spend(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    def broken(messages: Any) -> Any:
        raise RuntimeError("something nobody planned for")

    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM([as_json(PARSED), broken])))
    saved = trip(conn, trip_id)
    assert saved["status"] == "failed"
    assert saved["failure_reason"] == "RuntimeError: something nobody planned for"
    assert events(conn, trip_id)[-1][1] == "failed"
    assert spend(conn, trip_id)[0] == 1  # the parse call, recorded as it was made


async def test_spent_monthly_budget_stops_the_trip_before_any_model_call(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    conn.execute(
        "INSERT INTO llm_calls (purpose, model, prompt_tokens, completion_tokens, cached_tokens,"
        " cost_usd, seconds) VALUES ('parse', 'fake', 0, 0, 0, 5, 0)"
    )
    llm = FakeLLM(list(PLANNED))
    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, llm, monthly_budget_usd=5.0))
    saved = trip(conn, trip_id)
    assert saved["status"] == "failed" and "monthly budget" in saved["failure_reason"]
    assert llm.sent == []


async def test_what_is_left_of_the_month_caps_the_trip(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    # $0.03 left this month: three $0.01 calls, then the harness plans without the model.
    month_budget = store.month_spend_usd(conn) + 0.03
    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM(list(PLANNED)), monthly_budget_usd=month_budget))
    saved = trip(conn, trip_id)
    assert (saved["status"], saved["outcome"], saved["mode"]) == ("done", "planned", "degraded")
    assert saved["failure_reason"].startswith("agent loop failed: spent $0.0300")
    assert saved["fallbacks"] == ["agent", "explanation"]  # no money left to explain it either
    assert spend(conn, trip_id) == pytest.approx((3, 0.03))


async def test_timeout_fails_the_trip_and_ignores_what_the_thread_writes_later(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    def slow(messages: Any) -> Any:
        time.sleep(0.5)
        raise LLMUnavailable("gave up")  # then the harness records a failure of its own

    trip_id = queue(conn)
    await run_trip(trip_id, planner(conn, FakeLLM([slow, down]), timeout_seconds=0.1))
    assert trip(conn, trip_id)["failure_reason"] == "planning took longer than 0.1s"
    await asyncio.sleep(1.0)  # let the planning thread finish
    saved = trip(conn, trip_id)
    assert saved["status"] == "failed"
    assert saved["failure_reason"] == "planning took longer than 0.1s"
    assert [kind for _, kind in events(conn, trip_id)] == ["failed"]


async def test_a_finished_trip_is_not_planned_again(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    trip_id = queue(conn)
    conn.execute("UPDATE trips SET status = 'done' WHERE id = %s", (trip_id,))
    llm = FakeLLM(list(PLANNED))
    await run_trip(trip_id, planner(conn, llm))
    assert llm.sent == [] and trip(conn, trip_id)["attempts"] == 0


def test_events_notify_listeners(database_url: str) -> None:
    with (
        psycopg.connect(database_url, autocommit=True) as writer,
        psycopg.connect(database_url, autocommit=True) as listener,
    ):
        trip_id = queue(writer)
        try:
            listener.execute(f"LISTEN {EVENTS_CHANNEL}")
            assert store.start(writer, trip_id) == REQUEST
            assert store.record_event(writer, trip_id, "parsed", "{}") == 1
            assert store.record_event(writer, trip_id, "retrieved", "3 tool calls") == 2
            received = [n.payload for n in listener.notifies(timeout=2, stop_after=2)]
            assert received == [trip_id, trip_id]
        finally:
            writer.execute("DELETE FROM trips WHERE id = %s", (trip_id,))


async def test_deferring_by_name_queues_a_procrastinate_job(database_url: str) -> None:
    trip_id = str(uuid.uuid4())
    async with app.open_async():
        job_id = await app.configure_task(PLAN_TRIP).defer_async(trip_id=trip_id)
    with psycopg.connect(database_url, autocommit=True) as db:
        row = db.execute(
            "SELECT task_name, queue_name, args->>'trip_id' FROM procrastinate_jobs WHERE id = %s",
            (job_id,),
        ).fetchone()
        db.execute("DELETE FROM procrastinate_jobs WHERE id = %s", (job_id,))
    assert row == (PLAN_TRIP, "trips", trip_id)


async def test_saved_stops_carry_what_verification_found(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    from backend.llm.extraction import Finding
    from tests.integration.test_verification_stage import FakeProvider, stage

    rumour = Finding(status="permanently_closed", confidence="medium", evidence_quote="Closed?")
    provider = FakeProvider({"Blue Note Cellar": [(rumour, "forum.example", "web")]})
    trip_id = queue(conn)
    await run_trip(
        trip_id,
        planner(conn, FakeLLM(list(PLANNED)), verification=lambda llm: stage(provider)),
    )
    assert trip(conn, trip_id)["mode"] == "full"
    assert (2, "verified") in events(conn, trip_id)
    stops = conn.execute(
        "SELECT p.name, s.verified, s.flag, s.flag_sources FROM trip_stops s"
        " JOIN trip_days d ON d.id = s.day_id JOIN places p ON p.id = s.place_id"
        " WHERE d.trip_id = %s",
        (trip_id,),
    ).fetchall()
    by_name = {name: (verified, flag, sources) for name, verified, flag, sources in stops}
    assert by_name.pop("Blue Note Cellar") == (
        False,
        "may_be_closed",
        ["https://forum.example/Blue Note Cellar"],
    )
    assert by_name and all(v == (True, None, []) for v in by_name.values())


async def test_a_trip_saved_without_a_choice_plans_standard(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    """Standard planning by default (decision 13): no agent calls, only parse and explain."""
    row = conn.execute(
        "INSERT INTO trips (raw_request) VALUES (%s) RETURNING id::text", (REQUEST,)
    ).fetchone()
    assert row is not None
    llm = FakeLLM([as_json(PARSED), text("Two days of jazz and history.")])
    await run_trip(row[0], planner(conn, llm))
    assert trip(conn, row[0])["status"] == "done"
    assert [s["purpose"] for s in llm.sent] == ["parse", "explain"]


async def test_a_request_saying_nothing_it_likes_gets_asked_once(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    """No interests: the planner asks what the traveler likes, with quick answers, first."""
    plain = {**PARSED, "interests": [], "must_include": []}
    trip_id = queue(conn, "Two days in Lakeside from June 4", agent=False)
    await run_trip(trip_id, planner(conn, FakeLLM([as_json(plain)])))
    asked = trip(conn, trip_id)
    assert (asked["status"], asked["outcome"]) == ("done", "clarify")
    assert asked["question"].startswith("What would you like to do in Lakeside?")
    options = conn.execute(
        "SELECT question_options FROM trips WHERE id = %s", (trip_id,)
    ).fetchone()
    assert options is not None and "Live music" in options[0]["activities"]
    # Answered (even "surprise me"), it is never asked again: the trip plans.
    conn.execute(
        "UPDATE trips SET status = 'queued', outcome = NULL, clarifications = %s WHERE id = %s",
        (
            json.dumps([{"question": asked["question"], "answer": "surprise me", "at": "x"}]),
            trip_id,
        ),
    )
    await run_trip(trip_id, planner(conn, FakeLLM([as_json(plain), text("Two days in Lakeside.")])))
    assert trip(conn, trip_id)["outcome"] == "planned"
