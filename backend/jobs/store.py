"""What a planning job writes: trip status, progress events, the finished plan, and model spend.

Plain psycopg, like the harness the worker runs. Every write is its own transaction block, so on the
worker's autocommit connection each one is visible (and its NOTIFY delivered) as soon as it returns.

Writes are guarded by `status = 'running'`: once a trip is finished or failed, for instance by the
job's timeout while its planning thread is still going, anything that thread writes later is a
no-op rather than overwriting the recorded result.
"""

import json
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from backend.harness.orchestrator import TripOutcome
from backend.jobs.app import EVENTS_CHANNEL
from backend.llm.gateway import CallRecord
from backend.money import Money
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


def planning_choices(conn: psycopg.Connection[Any], trip_id: str) -> tuple[bool, list[str]]:
    """Whether the traveler chose thorough planning (the agent loop), and the questions already
    asked on this trip, so none is asked twice."""
    row = conn.execute(
        "SELECT use_agent, clarifications FROM trips WHERE id = %s", (trip_id,)
    ).fetchone()
    if row is None:
        return False, []
    return bool(row[0]), [str(c.get("question") or "") for c in row[1] or []]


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
            " question = %(question)s, question_options = %(options)s,"
            " explanation = %(explanation)s,"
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
                "options": None
                if outcome.question_options is None
                else json.dumps(outcome.question_options),
                "explanation": outcome.explanation,
                "binding": None if result is None else result.binding_constraint,
                "prompts": json.dumps(outcome.prompt_versions),
                "trip": trip_id,
            },
        ).fetchone()
        if updated is None:
            return False
        if (c := outcome.constraints) is not None:
            _save_constraints(conn, trip_id, c)
        _save_legs(conn, trip_id, outcome)
        _insert_days(conn, trip_id, outcome, lambda day: _leg_of(outcome, day))
        _notify(conn, trip_id)
    return True


def _save_constraints(conn: psycopg.Connection[Any], trip_id: str, c: Any) -> None:
    # An earlier run that stopped at a question can have saved what it understood.
    conn.execute("DELETE FROM trip_constraints WHERE trip_id = %s", (trip_id,))
    conn.execute(
        "INSERT INTO trip_constraints (trip_id, start_date, nights, travelers,"
        " budget_minor, budget_currency, day_start, day_end, interests, lodging_prefs,"
        " must_include, must_avoid)"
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


def _insert_days(
    conn: psycopg.Connection[Any],
    trip_id: str,
    outcome: TripOutcome,
    leg_of: Callable[[date], int | None],
) -> None:
    """The plan's days and stops, each day marked with its leg."""
    result = outcome.result
    for day in () if result is None else result.days:
        day_row = conn.execute(
            "INSERT INTO trip_days (trip_id, day_date, hotel_place_id, leg_sequence)"
            " VALUES (%s, %s, %s, %s) RETURNING id",
            (trip_id, day.date, day.hotel_id, leg_of(day.date)),
        ).fetchone()
        assert day_row is not None
        for sequence, stop in enumerate(day.stops, start=1):
            check = outcome.checks.get(stop.place_id)
            long = outcome.long_legs.get((day.date, stop.place_id))
            ride = None if long is None else long.ride
            bus = None if long is None else long.transit
            conn.execute(
                "INSERT INTO trip_stops (day_id, place_id, sequence, arrival, departure,"
                " travel_minutes_from_previous, meal, verified, flag, flag_sources, reasons,"
                " travel_mode, ride_minutes, ride_price_usd_minor, transit_minutes,"
                " transit_leave_at, transit_summary, transit_fare_minor, transit_fare_currency,"
                " transit_source)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
                " %s, %s)",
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
                    "walk" if long is None else long.mode,
                    None if ride is None else ride.minutes,
                    None if ride is None else int(ride.price_usd * 100),
                    None if bus is None else bus.minutes,
                    None if bus is None else bus.leave_at.time(),
                    None if bus is None else bus.summary,
                    None
                    if bus is None or bus.fare is None
                    else fare_minor(bus.fare, bus.fare_currency),
                    None if bus is None else bus.fare_currency,
                    None if bus is None else bus.source,
                ),
            )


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


# --- multi-city trips planned one job per leg (decision 13) -------------------------------------


def save_fan_out(
    conn: psycopg.Connection[Any], trip_id: str, outcome: TripOutcome, works: Sequence[Any]
) -> bool:
    """Record a multi-city trip handed to one job per leg: its constraints, its legs (pending,
    each with what its job plans with), its transfers. The trip stays running. False if it was no
    longer running."""
    c = outcome.constraints
    assert c is not None
    with conn.transaction():
        updated = conn.execute(
            "UPDATE trips SET fallbacks = %s, prompt_versions = %s,"
            " city_id = (SELECT id FROM cities WHERE slug = %s)"
            " WHERE id = %s AND status = 'running' RETURNING id",
            (
                json.dumps(outcome.fallbacks),
                json.dumps(outcome.prompt_versions),
                next((w.leg.city for w in works if w.leg.city), None),
                trip_id,
            ),
        ).fetchone()
        if updated is None:
            return False
        _save_constraints(conn, trip_id, c)
        conn.execute("DELETE FROM trip_days WHERE trip_id = %s", (trip_id,))
        outcome.legs = [w.leg for w in works]
        _save_legs(conn, trip_id, outcome)
        trip = c.model_dump(mode="json")
        for w in works:
            conn.execute(
                "UPDATE trip_legs SET status = 'pending', inputs = %s"
                " WHERE trip_id = %s AND sequence = %s",
                (Jsonb({**w.to_json(), "trip": trip}), trip_id, w.leg.sequence),
            )
    return True


def leg_work(
    conn: psycopg.Connection[Any], trip_id: str, sequence: int
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """A leg's row and its trip's, claimed for its job (status running). None if the trip isn't
    running or the leg was already planned."""
    with conn.transaction():
        row = conn.execute(
            "UPDATE trip_legs l SET status = 'running' FROM trips t"
            " WHERE l.trip_id = t.id AND t.id = %s AND l.sequence = %s AND t.status = 'running'"
            " AND l.status IN ('pending', 'running')"
            " RETURNING l.sequence, l.name, l.start_date, l.nights, l.budget_minor,"
            " l.budget_currency, l.inputs, t.home_currency, t.raw_request, t.use_agent",
            (trip_id, sequence),
        ).fetchone()
    if row is None:
        return None
    leg = {
        "sequence": row[0],
        "name": row[1],
        "start_date": row[2],
        "nights": row[3],
        "budget": None if row[4] is None else (row[4], row[5]),
        "inputs": row[6] or {},
    }
    return leg, {"home_currency": row[7], "request": row[8], "use_agent": bool(row[9])}


def save_leg(
    conn: psycopg.Connection[Any],
    trip_id: str,
    sequence: int,
    outcome: TripOutcome,
    leg: Any,
    facts: dict[str, Any],
) -> bool | None:
    """Write one leg's plan: its days and stops, and the leg done. Returns whether it was the last
    leg to finish (then the trip is ready to join), or None if the trip was no longer running.
    The trip row is locked while the legs are counted, so exactly one leg is last."""
    with conn.transaction():
        trip = conn.execute(
            "SELECT id FROM trips WHERE id = %s AND status = 'running' FOR UPDATE", (trip_id,)
        ).fetchone()
        if trip is None:
            return None
        conn.execute(
            "DELETE FROM trip_days WHERE trip_id = %s AND leg_sequence = %s", (trip_id, sequence)
        )
        _insert_days(conn, trip_id, outcome, lambda _day: sequence)
        conn.execute(
            "UPDATE trip_legs SET status = %s, city_id = (SELECT id FROM cities WHERE slug = %s),"
            " mode = %s, walking_times = %s, fallbacks = %s, hotel_place_id = %s, note = %s,"
            " facts = %s WHERE trip_id = %s AND sequence = %s",
            (
                "done" if outcome.result is not None or leg.note else "failed",
                leg.city,
                leg.mode,
                leg.walking_times,
                json.dumps(leg.fallbacks),
                leg.hotel_id,
                leg.note,
                Jsonb(facts),
                trip_id,
                sequence,
            ),
        )
        return _legs_left(conn, trip_id) == 0


def leg_failed(
    conn: psycopg.Connection[Any], trip_id: str, sequence: int, reason: str
) -> bool | None:
    """A leg whose job failed (an error, its time limit): failed, with the reason. Returns whether
    it was the last leg to finish, or None if the trip was no longer running."""
    with conn.transaction():
        trip = conn.execute(
            "SELECT id FROM trips WHERE id = %s AND status = 'running' FOR UPDATE", (trip_id,)
        ).fetchone()
        if trip is None:
            return None
        conn.execute(
            "UPDATE trip_legs SET status = 'failed', mode = 'basic',"
            " fallbacks = fallbacks || '[\"leg_basic\"]'::jsonb,"
            " facts = jsonb_build_object('city', name, 'dates',"
            "   start_date::text || ', ' || nights || ' nights', 'basic', true, 'status', 'basic',"
            "   'failure_reason', CAST(%s AS text))"
            " WHERE trip_id = %s AND sequence = %s AND status IN ('pending', 'running')",
            (reason, trip_id, sequence),
        )
        return _legs_left(conn, trip_id) == 0


def _legs_left(conn: psycopg.Connection[Any], trip_id: str) -> int:
    row = conn.execute(
        "SELECT count(*) FROM trip_legs WHERE trip_id = %s AND status IN ('pending', 'running')",
        (trip_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


def fan_in(conn: psycopg.Connection[Any], trip_id: str) -> dict[str, Any] | None:
    """What the job joining a multi-city trip needs: the trip, its legs (with their facts) and
    its transfers. None if the trip isn't running."""
    trip = conn.execute(
        "SELECT raw_request, home_currency, fallbacks, prompt_versions FROM trips"
        " WHERE id = %s AND status = 'running'",
        (trip_id,),
    ).fetchone()
    if trip is None:
        return None
    legs = conn.execute(
        "SELECT l.sequence, l.name, l.status, l.mode, l.walking_times, l.fallbacks, l.note,"
        " l.facts, l.inputs, c.slug FROM trip_legs l LEFT JOIN cities c ON c.id = l.city_id"
        " WHERE l.trip_id = %s ORDER BY l.sequence",
        (trip_id,),
    ).fetchall()
    transfers = conn.execute(
        "SELECT a.name, b.name, t.travel_date, t.mode, t.minutes, t.price_minor, t.price_currency"
        " FROM trip_transfers t"
        " JOIN trip_legs a ON a.trip_id = t.trip_id AND a.sequence = t.from_sequence"
        " JOIN trip_legs b ON b.trip_id = t.trip_id AND b.sequence = t.to_sequence"
        " WHERE t.trip_id = %s ORDER BY t.from_sequence",
        (trip_id,),
    ).fetchall()
    return {
        "request": trip[0],
        "home_currency": trip[1],
        "fallbacks": list(trip[2] or []),
        "prompt_versions": dict(trip[3] or {}),
        "legs": [
            {
                "sequence": r[0],
                "name": r[1],
                "status": r[2],
                "mode": r[3],
                "walking_times": r[4],
                "fallbacks": list(r[5] or []),
                "note": r[6],
                "facts": r[7] or {},
                "trip": (r[8] or {}).get("trip"),
                "city": r[9],
            }
            for r in legs
        ],
        "transfers": transfers,
    }


def finish_fan_out(
    conn: psycopg.Connection[Any],
    trip_id: str,
    *,
    status: str,
    mode: str,
    fallbacks: Sequence[str],
    failure_reason: str | None,
    walking_times: str | None,
    binding: str | None,
    explanation: str | None,
    fx_rate_date: str | None,
) -> bool:
    """Mark a multi-city trip done once its legs are joined. False if it wasn't running."""
    with conn.transaction():
        updated = conn.execute(
            "UPDATE trips SET status = 'done', outcome = %s, mode = %s, fallbacks = %s,"
            " failure_reason = %s, walking_times = %s, binding_constraint = %s,"
            " explanation = %s, fx_rate_date = %s, finished_at = now(),"
            " snapshot_date = (SELECT snapshot_date FROM cities WHERE id = trips.city_id)"
            " WHERE id = %s AND status = 'running' RETURNING id",
            (
                status,
                mode,
                json.dumps(list(fallbacks)),
                failure_reason,
                walking_times,
                binding,
                explanation,
                fx_rate_date,
                trip_id,
            ),
        ).fetchone()
        if updated is None:
            return False
        _notify(conn, trip_id)
    return True


def fare_minor(amount: Any, currency: str | None) -> int | None:
    """A transit fare in its currency's minor units; None if the currency isn't a real one."""
    try:
        return Money.of(amount, str(currency)).minor
    except ValueError:
        return None
