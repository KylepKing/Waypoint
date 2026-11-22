"""What a planning job writes: trip status, progress events, the finished plan, and model spend.

Plain psycopg, like the harness the worker runs. Every write is its own transaction block, so on the
worker's autocommit connection each one is visible (and its NOTIFY delivered) as soon as it returns.

Writes are guarded by `status = 'running'`: once a trip is finished or failed, for instance by the
job's timeout while its planning thread is still going, anything that thread writes later is a
no-op rather than overwriting the recorded result.
"""

import json
from collections.abc import Sequence
from typing import Any

import psycopg

from backend.harness.orchestrator import TripOutcome
from backend.jobs.app import EVENTS_CHANNEL
from backend.llm.gateway import CallRecord
from backend.solvers.models import clock


def start(conn: psycopg.Connection[Any], trip_id: str) -> str | None:
    """Mark a queued trip as running and return its request, or None if it isn't waiting to run.
    A trip still `running` is taken again: its last worker died before finishing it."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE trips SET status = 'running', attempts = attempts + 1, started_at = now()"
            " WHERE id = %s AND status IN ('queued', 'running')"
            " RETURNING raw_request, clarifications",
            (trip_id,),
        ).fetchone()
    return None if row is None else full_request(str(row[0]), row[1])


def full_request(request: str, clarifications: Sequence[dict[str, str]]) -> str:
    """The request with each question asked since and its answer, as the planner reads it."""
    parts = [request]
    for c in clarifications:
        parts.append(f"You asked: {c['question']}\nThe traveler answered: {c['answer']}")
    return "\n\n".join(parts)


def home_currency(conn: psycopg.Connection[Any], trip_id: str) -> str | None:
    """The traveler's own currency (ISO 4217), if it was known when the trip was created."""
    row = conn.execute("SELECT home_currency FROM trips WHERE id = %s", (trip_id,)).fetchone()
    return None if row is None or row[0] is None else str(row[0])


def record_event(
    conn: psycopg.Connection[Any], trip_id: str, event_type: str, detail: str
) -> int | None:
    """Append an event to a running trip and notify listeners. Returns its sequence number."""
    with conn.transaction():
        row = conn.execute(
            "INSERT INTO trip_events (trip_id, seq, event_type, payload)"
            " SELECT t.id,"
            "        COALESCE((SELECT max(seq) FROM trip_events WHERE trip_id = t.id), 0) + 1,"
            "        %s, %s"
            " FROM trips t WHERE t.id = %s AND t.status = 'running'"
            " RETURNING seq",
            (event_type, json.dumps({"detail": detail}), trip_id),
        ).fetchone()
        if row is not None:
            _notify(conn, trip_id)
    return None if row is None else int(row[0])


def fail(
    conn: psycopg.Connection[Any], trip_id: str, reason: str, fallbacks: Sequence[str] = ()
) -> bool:
    """Record a running trip as failed, with a `failed` event. False if it wasn't running."""
    with conn.transaction():
        if record_event(conn, trip_id, "failed", reason) is None:
            return False
        conn.execute(
            "UPDATE trips SET status = 'failed', failure_reason = %s, fallbacks = %s,"
            " finished_at = now() WHERE id = %s",
            (reason, json.dumps(list(fallbacks)), trip_id),
        )
    return True


def save_outcome(conn: psycopg.Connection[Any], trip_id: str, outcome: TripOutcome) -> bool:
    """Write a finished plan: the trip's result, its constraints, and its days and stops, in one
    transaction. False if the trip was no longer running, in which case nothing is written."""
    assert outcome.status != "failed", "a failed outcome is recorded with fail()"
    result = outcome.result
    with conn.transaction():
        updated = conn.execute(
            "UPDATE trips SET status = 'done', outcome = %(outcome)s, mode = %(mode)s,"
            " failure_reason = %(failure_reason)s, fallbacks = %(fallbacks)s,"
            " fx_rate_date = %(fx_rate_date)s, walking_times = %(walking_times)s,"
            " city_id = (SELECT id FROM cities WHERE slug = %(city)s),"
            " snapshot_date = (SELECT snapshot_date FROM cities WHERE slug = %(city)s),"
            " question = %(question)s, explanation = %(explanation)s,"
            " binding_constraint = %(binding)s, prompt_versions = %(prompts)s, finished_at = now()"
            " WHERE id = %(trip)s AND status = 'running' RETURNING id",
            {
                "outcome": outcome.status,
                "mode": outcome.mode,
                "failure_reason": outcome.failure_reason,
                "fallbacks": json.dumps(outcome.fallbacks),
                "fx_rate_date": outcome.fx_rate_date,
                "walking_times": outcome.walking_times,
                "city": outcome.city,
                "question": outcome.question,
                "explanation": outcome.explanation,
                "binding": None if result is None else result.binding_constraint,
                "prompts": json.dumps(outcome.prompt_versions),
                "trip": trip_id,
            },
        ).fetchone()
        if updated is None:
            return False
        if (c := outcome.constraints) is not None:
            # An earlier run that stopped at a question can have saved what it understood.
            conn.execute("DELETE FROM trip_constraints WHERE trip_id = %s", (trip_id,))
            conn.execute(
                "INSERT INTO trip_constraints (trip_id, start_date, nights, travelers,"
                " budget_minor, budget_currency, day_start, day_end, interests, lodging_prefs,"
                " must_include,"
                " must_avoid)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    trip_id,
                    c.start_date,
                    c.nights,
                    c.travelers,
                    None if c.budget is None else c.budget.minor,
                    None if c.budget is None else c.budget.currency,
                    c.day_start,
                    c.day_end,
                    json.dumps(c.interests),
                    json.dumps(c.lodging_prefs),
                    json.dumps(c.must_include),
                    json.dumps(c.must_avoid),
                ),
            )
        for day in () if result is None else result.days:
            day_row = conn.execute(
                "INSERT INTO trip_days (trip_id, day_date, hotel_place_id) VALUES (%s, %s, %s)"
                " RETURNING id",
                (trip_id, day.date, day.hotel_id),
            ).fetchone()
            assert day_row is not None
            for sequence, stop in enumerate(day.stops, start=1):
                check = outcome.checks.get(stop.place_id)
                conn.execute(
                    "INSERT INTO trip_stops (day_id, place_id, sequence, arrival, departure,"
                    " travel_minutes_from_previous, meal, verified, flag, flag_sources, reasons)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        day_row[0],
                        stop.place_id,
                        sequence,
                        clock(stop.arrival),
                        clock(stop.departure),
                        stop.travel_minutes_from_previous,
                        stop.meal,
                        check is not None and check.verified,
                        None if check is None else check.flag,
                        json.dumps([] if check is None or check.flag is None else check.sources),
                        json.dumps(list(outcome.reasons.get(stop.place_id, ()))),
                    ),
                )
        _notify(conn, trip_id)
    return True


def record_call(conn: psycopg.Connection[Any], trip_id: str, call: CallRecord) -> None:
    with conn.transaction():
        conn.execute(
            "INSERT INTO llm_calls (trip_id, purpose, model, prompt_tokens, completion_tokens,"
            " cached_tokens, cost_usd, seconds) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                trip_id,
                call.purpose,
                call.model,
                call.prompt_tokens,
                call.completion_tokens,
                call.cached_tokens,
                call.cost_usd,
                call.seconds,
            ),
        )


def month_spend_usd(conn: psycopg.Connection[Any]) -> float:
    """Model spend so far this calendar month (UTC, the database's timezone)."""
    row = conn.execute(
        "SELECT COALESCE(sum(cost_usd), 0)::float FROM llm_calls"
        " WHERE created_at >= date_trunc('month', now())"
    ).fetchone()
    assert row is not None
    return float(row[0])


def _notify(conn: psycopg.Connection[Any], trip_id: str) -> None:
    conn.execute("SELECT pg_notify(%s, %s)", (EVENTS_CHANNEL, trip_id))
