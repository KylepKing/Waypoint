"""What a planning job writes: trip status, progress events, the finished plan, and model spend.

Plain psycopg, like the harness the worker runs. Every write is its own transaction block, so on the
worker's autocommit connection each one is visible (and its NOTIFY delivered) as soon as it returns.

Writes are guarded by `status = 'running'`: once a trip is finished or failed, for instance by the
job's timeout while its planning thread is still going, anything that thread writes later is a
no-op rather than overwriting the recorded result.
"""

import json
from collections.abc import Sequence
from datetime import date, timedelta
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


def trip_inputs(
    conn: psycopg.Connection[Any], trip_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """The trip card's fields (None for a written request) and the suggested cities the traveler
    accepted (decision 13)."""
    row = conn.execute("SELECT card, chosen FROM trips WHERE id = %s", (trip_id,)).fetchone()
    if row is None:
        return None, []
    return row[0], list(row[1] or [])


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
        _save_legs(conn, trip_id, outcome)
        for day in () if result is None else result.days:
            day_row = conn.execute(
                "INSERT INTO trip_days (trip_id, day_date, hotel_place_id, leg_sequence)"
                " VALUES (%s, %s, %s, %s) RETURNING id",
                (trip_id, day.date, day.hotel_id, _leg_of(outcome, day.date)),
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


def _leg_of(outcome: TripOutcome, day: date) -> int | None:
    """The sequence of the leg a date belongs to (decision 13)."""
    for leg in outcome.legs:
        if leg.start_date <= day < leg.start_date + timedelta(days=leg.nights):
            return leg.sequence
    return None


def _save_legs(conn: psycopg.Connection[Any], trip_id: str, outcome: TripOutcome) -> None:
    """The trip's legs, transfers and suggested cities (decision 13), replacing an earlier run's.
    Suggestions are kept across runs, numbered by round, so accepted ones can be learned from."""
    conn.execute("DELETE FROM trip_legs WHERE trip_id = %s", (trip_id,))
    conn.execute("DELETE FROM trip_transfers WHERE trip_id = %s", (trip_id,))
    for leg in outcome.legs:
        conn.execute(
            "INSERT INTO trip_legs (trip_id, sequence, name, city_id, start_date, nights,"
            " budget_minor, budget_currency, hotel_place_id, mode, walking_times, fallbacks, note)"
            " VALUES (%s, %s, %s, (SELECT id FROM cities WHERE slug = %s), %s, %s, %s, %s,"
            " %s, %s, %s, %s, %s)",
            (
                trip_id,
                leg.sequence,
                leg.name,
                leg.city,
                leg.start_date,
                leg.nights,
                None if leg.budget is None else leg.budget.minor,
                None if leg.budget is None else leg.budget.currency,
                leg.hotel_id,
                leg.mode,
                leg.walking_times,
                json.dumps(leg.fallbacks),
                leg.note,
            ),
        )
    for t in outcome.transfers:
        est = t.estimate
        conn.execute(
            "INSERT INTO trip_transfers (trip_id, from_sequence, to_sequence, travel_date, mode,"
            " depart, arrive, minutes, distance_km, price_minor, price_currency, source)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                trip_id,
                t.from_sequence,
                t.to_sequence,
                t.date,
                est.mode,
                est.depart,
                est.arrive,
                est.minutes,
                est.distance_km,
                None if t.price is None else t.price.minor,
                None if t.price is None else t.price.currency,
                est.source,
            ),
        )
    if outcome.status == "suggest" and outcome.constraints is not None:
        c = outcome.constraints
        slots = c.open_slots
        given = sum(leg.nights or 0 for leg in c.legs)
        conn.execute(
            "UPDATE trips SET open_slots = %s WHERE id = %s",
            (
                json.dumps(
                    None
                    if slots is None
                    else {"min": slots.min, "max": slots.max, "nights": c.nights - given}
                ),
                trip_id,
            ),
        )
        row = conn.execute(
            "SELECT coalesce(max(round), 0) + 1 FROM trip_suggestions WHERE trip_id = %s",
            (trip_id,),
        ).fetchone()
        assert row is not None
        for s in outcome.suggestions:
            travel = s.travel
            conn.execute(
                "INSERT INTO trip_suggestions (trip_id, round, geonames_id, name, score, parts,"
                " reasons, nights, travel) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    trip_id,
                    row[0],
                    s.geonames_id,
                    s.name,
                    s.score,
                    json.dumps(s.parts),
                    s.reasons or None,
                    s.nights,
                    json.dumps(
                        {
                            "mode": None if travel is None else travel.mode,
                            "minutes": None if travel is None else travel.minutes,
                            "distance_km": None if travel is None else travel.distance_km,
                            "price_usd": None if travel is None else str(travel.price_usd),
                            "from_name": s.from_name,
                            "day_trip_from": s.day_trip_from,
                            "loaded": s.loaded,
                            "region": s.region,
                            "country": c.country,
                            "matched": s.matched,
                            "sources": s.sources,
                        }
                    ),
                ),
            )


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
