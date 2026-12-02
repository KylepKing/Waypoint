"""Trip endpoints (spec: "Job pipeline and API"). Planning runs in the worker; these only queue it
and read back what it wrote.

    POST /trips               queue a trip, idempotently, and return at once (a written request,
                              or the trip card's fields: decision 13)
    POST /trips/{id}/answer   answer the planner's question, or choose suggested cities
    GET  /trips/{id}          the trip's full current state, with its legs, transfers and
                              suggested cities
    GET  /trips/{id}/events   its progress as server-sent events, resumable with Last-Event-ID

A trip whose worker stopped while planning it (a restart, a crash) would wait forever: reading it
marks it failed with the reason, so it can be planned again (decision 13, finding 11).
"""

import hashlib
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api import events
from backend.api.currency import COOKIE, detect_home_currency, money_view, reader_locale
from backend.api.schemas import (
    CityRef,
    LegView,
    MoneyView,
    PlaceRef,
    RatesNote,
    RideView,
    SuggestionsView,
    SuggestionTravel,
    SuggestionView,
    TransferView,
    TransitView,
    TripAccepted,
    TripAnswer,
    TripCard,
    TripConstraintsView,
    TripCreate,
    TripDayView,
    TripStopView,
    TripView,
)
from backend.config import get_settings
from backend.db.session import get_session
from backend.jobs.app import PLAN_TRIP, TRIPS_QUEUE
from backend.jobs.app import defer_app as jobs
from backend.rates import ATTRIBUTION_URL, SOURCE, RateTable

logger = logging.getLogger(__name__)
router = APIRouter()
Session = Annotated[AsyncSession, Depends(get_session)]


def request_key(request: str, today: str) -> str:
    """The idempotency key for a request sent without one: the same words on the same day are the
    same trip, so a double submit plans once. The spec's key also hashes the data snapshot date,
    which isn't known until the worker has parsed out the city; the day stands in for it, and also
    keeps relative dates ("this weekend") from returning a trip planned for another week."""
    normalized = " ".join(request.lower().split())
    return "request:" + hashlib.sha256(f"{today}|{normalized}".encode()).hexdigest()


@router.post("/trips", status_code=status.HTTP_202_ACCEPTED)
async def create_trip(
    body: TripCreate,
    request: Request,
    response: Response,
    session: Session,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=200)] = None,
) -> TripAccepted:
    """Queue a trip and return its id. A repeat of an earlier submit (same Idempotency-Key, or the
    same request on the same day without one) returns the existing trip with 200 instead of 202.

    The traveler's home currency is detected (backend/api/currency.py), saved with the trip and
    remembered in a cookie, so their next trip starts from it."""
    edge_header = get_settings().edge_country_header
    home, _ = detect_home_currency(
        chosen=body.home_currency,
        cookie=request.cookies.get(COOKIE),
        accept_language=request.headers.get("accept-language"),
        edge_country=request.headers.get(edge_header) if edge_header else None,
    )
    if home is not None:
        response.set_cookie(
            COOKIE,
            home,
            max_age=365 * 24 * 3600,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
    words = body.request.strip()
    card = None
    if body.card is not None:
        card = await _checked_card(session, body.card)
        words = _card_request(card, words)
    if not words:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "describe the trip")
    key = (
        f"client:{idempotency_key}"
        if idempotency_key
        else request_key(
            words + (" [thorough]" if body.agent else ""), datetime.now(UTC).date().isoformat()
        )
    )
    created = (
        await session.execute(
            text(
                "INSERT INTO trips (raw_request, idempotency_key, home_currency, card, use_agent)"
                " VALUES (:request, :key, :home, CAST(:card AS jsonb), :agent)"
                " ON CONFLICT (idempotency_key) DO NOTHING RETURNING id, status"
            ),
            {
                "request": words,
                "key": key,
                "home": home,
                "card": None if card is None else json.dumps(card, default=str),
                "agent": body.agent,
            },
        )
    ).first()
    if created is None:
        existing = (
            await session.execute(
                text("SELECT id, status, raw_request FROM trips WHERE idempotency_key = :key"),
                {"key": key},
            )
        ).one()
        # A client's key must keep meaning one request. A derived key already matched the
        # request, up to case and spacing.
        if idempotency_key and existing.raw_request != words:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "this Idempotency-Key was used for a different request"
            )
        response.status_code = status.HTTP_200_OK
        return TripAccepted(trip_id=existing.id, status=existing.status)

    # Committed before deferring, or the worker could pick the job up before the row exists.
    await session.commit()
    try:
        await jobs.configure_task(PLAN_TRIP, queue=TRIPS_QUEUE).defer_async(trip_id=str(created.id))
    except Exception:
        logger.exception("could not queue trip %s", created.id)
        # Undo the trip, so a retry with the same key queues it afresh instead of finding it.
        await session.execute(text("DELETE FROM trips WHERE id = :id"), {"id": created.id})
        await session.commit()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the job queue is unavailable"
        ) from None
    return TripAccepted(trip_id=created.id, status=created.status)


MAX_CLARIFICATIONS = 5  # each answer plans again, which spends model money
SUGGEST_QUESTION = "Which other cities would you like to add?"


@router.post("/trips/{trip_id}/answer", status_code=status.HTTP_202_ACCEPTED)
async def answer_trip(trip_id: uuid.UUID, body: TripAnswer, session: Session) -> TripAccepted:
    """Answer the question the planner stopped at, or choose among the cities it suggested: the
    same trip is queued again, and planned from the request with the question and answer added
    (and the chosen cities as legs). 409 if it isn't waiting for an answer."""
    answer = " ".join(body.answer.split())
    chosen = await _checked_choices(session, trip_id, body) if body.choices else []
    if chosen:
        added = ", ".join(f"{c['name']} ({c['nights'] or 'some'} nights)" for c in chosen)
        answer = f"{answer} Add: {added}." if answer else f"Add: {added}."
    # Guarded by the state it leaves, so a double submit queues one job.
    asked = (
        await session.execute(
            text(
                "UPDATE trips t SET status = 'queued', outcome = NULL, question = NULL,"
                " question_options = NULL, started_at = NULL, finished_at = NULL,"
                " chosen = t.chosen || CAST(:chosen AS jsonb),"
                " clarifications = t.clarifications || jsonb_build_array(jsonb_build_object("
                "  'question', coalesce(old.question, CAST(:suggested AS text)),"
                "  'answer', CAST(:answer AS text), 'at', now()))"
                " FROM (SELECT id, question, outcome, finished_at FROM trips WHERE id = :id"
                "       FOR UPDATE) old"
                " WHERE t.id = old.id AND t.status = 'done' AND t.outcome IN ('clarify', 'suggest')"
                " AND jsonb_array_length(t.clarifications) < :most"
                " RETURNING old.question, old.outcome, old.finished_at"
            ),
            {
                "id": trip_id,
                "answer": answer,
                "chosen": json.dumps(chosen),
                "suggested": SUGGEST_QUESTION,
                "most": MAX_CLARIFICATIONS,
            },
        )
    ).first()
    if asked is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this trip isn't waiting for an answer")
    await session.commit()
    try:
        await jobs.configure_task(PLAN_TRIP, queue=TRIPS_QUEUE).defer_async(trip_id=str(trip_id))
    except Exception:
        logger.exception("could not queue trip %s", trip_id)
        # Back to waiting for the answer, so it can be sent again.
        await session.execute(
            text(
                "UPDATE trips SET status = 'done', outcome = :outcome, question = :question,"
                " finished_at = :finished, clarifications = clarifications - (-1),"
                " chosen = CASE WHEN :undo > 0"
                "   THEN (SELECT coalesce(jsonb_agg(e), '[]'::jsonb) FROM (SELECT e FROM"
                "         jsonb_array_elements(chosen) WITH ORDINALITY x(e, i)"
                "         WHERE i <= jsonb_array_length(chosen) - :undo) kept)"
                "   ELSE chosen END"
                " WHERE id = :id AND status = 'queued'"
            ),
            {
                "id": trip_id,
                "outcome": asked.outcome,
                "question": asked.question,
                "finished": asked.finished_at,
                "undo": len(chosen),
            },
        )
        await session.commit()
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the job queue is unavailable"
        ) from None
    return TripAccepted(trip_id=trip_id, status="queued")


@router.get("/trips/{trip_id}")
async def get_trip(
    trip_id: uuid.UUID,
    session: Session,
    accept_language: Annotated[str | None, Header()] = None,
) -> TripView:
    """The trip as it stands. Prices are in their own currency, formatted for the reader's
    Accept-Language, with the traveler's home-currency equivalent where it differs."""
    trip = (
        await session.execute(
            text(
                "SELECT t.*, c.slug AS city_slug, c.name AS city_name, c.currency AS city_currency,"
                " c.snapshot_date AS city_snapshot_date,"
                " (SELECT COALESCE(max(seq), 0) FROM trip_events WHERE trip_id = t.id) AS last_seq"
                " FROM trips t LEFT JOIN cities c ON c.id = t.city_id WHERE t.id = :id"
            ),
            {"id": trip_id},
        )
    ).first()
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such trip")
    if await _recover_if_stuck(session, trip):
        return await get_trip(trip_id, session, accept_language)
    constraints = (
        await session.execute(
            text("SELECT * FROM trip_constraints WHERE trip_id = :id"), {"id": trip_id}
        )
    ).first()
    locale = reader_locale(accept_language)
    home = trip.home_currency
    rates = await _rates(session, trip.fx_rate_date) if home else None
    shown = _Shown(home, rates, locale)
    budget = (
        None
        if constraints is None
        else shown.money(constraints.budget_minor, constraints.budget_currency)
    )
    days = await _days(session, trip_id, shown)
    return TripView(
        id=trip.id,
        status=trip.status,
        request=trip.raw_request,
        clarifications=trip.clarifications,
        created_at=trip.created_at,
        started_at=trip.started_at,
        finished_at=trip.finished_at,
        outcome=trip.outcome,
        mode=trip.mode,
        failure_reason=trip.failure_reason,
        home_currency=trip.home_currency,
        fx_rate_date=trip.fx_rate_date,
        walking_times=trip.walking_times,
        fallbacks=trip.fallbacks,
        question=trip.question,
        explanation=trip.explanation,
        binding_constraint=trip.binding_constraint,
        city=None
        if trip.city_slug is None
        else CityRef(
            slug=trip.city_slug,
            name=trip.city_name,
            currency=trip.city_currency,
            snapshot_date=trip.city_snapshot_date,
        ),
        constraints=None
        if constraints is None
        else TripConstraintsView.model_validate(constraints, from_attributes=True).model_copy(
            update={"budget": budget}
        ),
        days=days,
        legs=await _legs(session, trip_id, shown),
        transfers=await _transfers(session, trip_id, shown),
        suggestions=await _suggestions(session, trip, shown) if trip.outcome == "suggest" else None,
        card=trip.card,
        agent=trip.use_agent,
        question_options=trip.question_options,
        rates=None
        if rates is None or not shown.converted
        else RatesNote(
            rate_date=rates.rate_date,
            attribution="Rates By Exchange Rate API",
            attribution_url=ATTRIBUTION_URL,
        ),
        last_event_seq=trip.last_seq,
    )


@router.get("/trips/{trip_id}/events")
async def trip_events(
    trip_id: uuid.UUID,
    session: Session,
    last_event_id: Annotated[str | None, Header()] = None,
    after: Annotated[
        int | None, Query(ge=0, description="like Last-Event-ID, for a fresh page")
    ] = None,
) -> StreamingResponse:
    """Server-sent events for the trip's stages, from after `Last-Event-ID` (a browser's
    EventSource sends it on reconnect) or `after`, else from the start. Ends with an `end` event
    once the trip is done or failed."""
    exists = await session.scalar(text("SELECT 1 FROM trips WHERE id = :id"), {"id": trip_id})
    if exists is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such trip")
    start = after or 0
    if last_event_id is not None:
        if not last_event_id.isdigit():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Last-Event-ID must be a number")
        start = int(last_event_id)
    return StreamingResponse(
        events.stream(trip_id, start),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class _Shown:
    """Formats a trip's amounts for one reader, noting whether any was converted (the response
    must then carry the rates' date and source)."""

    def __init__(self, home: str | None, rates: RateTable | None, locale: str):
        self.home, self.rates, self.locale = home, rates, locale
        self.converted = False

    def money(self, minor: int | None, currency: str | None) -> MoneyView | None:
        view = money_view(minor, currency, home=self.home, rates=self.rates, locale=self.locale)
        self.converted = self.converted or (view is not None and view.home is not None)
        return view


async def _rates(session: AsyncSession, on: date | None) -> RateTable | None:
    """The stored rates of the day the trip was planned with, else the newest that aren't too
    old. Read only: the worker fetches them (backend/rates.py)."""
    if on is None:
        oldest = datetime.now(UTC).date() - timedelta(days=get_settings().fx_max_age_days)
        day = await session.scalar(
            text(
                "SELECT max(rate_date) FROM exchange_rates"
                " WHERE source = :source AND rate_date >= :oldest"
            ),
            {"source": SOURCE, "oldest": oldest},
        )
    else:
        day = on
    if day is None:
        return None
    rows = (
        await session.execute(
            text(
                "SELECT currency, per_usd FROM exchange_rates"
                " WHERE source = :source AND rate_date = :day"
            ),
            {"source": SOURCE, "day": day},
        )
    ).all()
    return RateTable(day, {c: Decimal(r) for c, r in rows}) if rows else None


async def _days(session: AsyncSession, trip_id: uuid.UUID, shown: _Shown) -> list[TripDayView]:
    rows = (
        await session.execute(
            text(
                "SELECT d.id AS day_id, d.day_date,"
                " h.id AS h_id, h.name AS h_name, h.category AS h_category,"
                " ST_Y(h.location::geometry) AS h_lat, ST_X(h.location::geometry) AS h_lon,"
                " s.sequence, s.arrival, s.departure, s.travel_minutes_from_previous, s.meal,"
                " s.verified, s.flag, s.flag_sources, s.reasons, d.leg_sequence,"
                " s.travel_mode, s.ride_minutes, s.ride_price_usd_minor, s.transit_minutes,"
                " s.transit_leave_at, s.transit_summary, s.transit_fare_minor,"
                " s.transit_fare_currency, s.transit_source,"
                " h.description AS h_description, h.description_source AS h_description_source,"
                " h.description_source_url AS h_description_source_url,"
                " p.description AS p_description, p.description_source AS p_description_source,"
                " p.description_source_url AS p_description_source_url,"
                " h.price_minor AS h_price, hc.currency AS h_currency,"
                " p.price_minor AS p_price, pc.currency AS p_currency,"
                " p.id AS p_id, p.name AS p_name, p.category AS p_category,"
                " ST_Y(p.location::geometry) AS p_lat, ST_X(p.location::geometry) AS p_lon"
                " FROM trip_days d"
                " LEFT JOIN places h ON h.id = d.hotel_place_id"
                " LEFT JOIN trip_stops s ON s.day_id = d.id"
                " LEFT JOIN places p ON p.id = s.place_id"
                " LEFT JOIN cities hc ON hc.id = h.city_id"
                " LEFT JOIN cities pc ON pc.id = p.city_id"
                " WHERE d.trip_id = :id ORDER BY d.day_date, s.sequence"
            ),
            {"id": trip_id},
        )
    ).all()
    days: dict[uuid.UUID, TripDayView] = {}
    for r in rows:
        day = days.get(r.day_id)
        if day is None:
            day = days[r.day_id] = TripDayView(
                date=r.day_date,
                leg_sequence=r.leg_sequence,
                hotel=_place(r, "h"),
                stops=[],
                hotel_price_per_night=shown.money(r.h_price, r.h_currency),
            )
        if r.sequence is not None:
            place = _place(r, "p")
            assert place is not None  # trip_stops.place_id is NOT NULL
            day.stops.append(
                TripStopView(
                    sequence=r.sequence,
                    place=place,
                    arrival=r.arrival,
                    departure=r.departure,
                    travel_minutes_from_previous=r.travel_minutes_from_previous,
                    meal=r.meal,
                    verified=r.verified,
                    flag=r.flag,
                    flag_sources=r.flag_sources,
                    reasons=r.reasons or [],
                    price=shown.money(r.p_price, r.p_currency),
                    travel_mode=r.travel_mode,
                    ride=None
                    if r.ride_minutes is None
                    else RideView(
                        minutes=r.ride_minutes, price=shown.money(r.ride_price_usd_minor, "USD")
                    ),
                    transit=None
                    if r.transit_minutes is None
                    else TransitView(
                        minutes=r.transit_minutes,
                        leave_at=r.transit_leave_at,
                        summary=r.transit_summary or "",
                        fare=shown.money(r.transit_fare_minor, r.transit_fare_currency),
                        source=r.transit_source,
                    ),
                )
            )
    return list(days.values())


def _place(row: Any, prefix: str) -> PlaceRef | None:
    m = row._mapping
    if m[f"{prefix}_id"] is None:
        return None
    return PlaceRef(
        id=m[f"{prefix}_id"],
        name=m[f"{prefix}_name"],
        category=m[f"{prefix}_category"],
        lat=m[f"{prefix}_lat"],
        lon=m[f"{prefix}_lon"],
        description=m[f"{prefix}_description"],
        description_source=m[f"{prefix}_description_source"],
        description_source_url=m[f"{prefix}_description_source_url"],
    )


# --- the trip card, suggested cities and legs (decision 13) ---------------------------------------


async def _checked_card(session: AsyncSession, card: TripCard) -> dict[str, Any]:
    """The card with each city's catalogue name and region, after checking that every city is in
    the catalogue and in the card's country (422 otherwise): only real places get planned."""
    country = card.country.upper()
    rows = (
        await session.execute(
            text(
                "SELECT geonames_id, name, region, country FROM city_catalog"
                " WHERE geonames_id = ANY(:ids)"
            ),
            {"ids": [c.geonames_id for c in card.cities]},
        )
    ).all()
    found = {r.geonames_id: r for r in rows}
    problems = [
        f"{c.geonames_id} isn't a known city" for c in card.cities if c.geonames_id not in found
    ]
    problems += [f"{r.name} isn't in {country}" for r in rows if r.country != country]
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(problems))
    data = card.model_dump(mode="json")
    data["country"] = country
    data["cities"] = [
        {
            "geonames_id": c.geonames_id,
            "name": found[c.geonames_id].name,
            "region": found[c.geonames_id].region,
            "nights": c.nights,
        }
        for c in card.cities
    ]
    return data


def _card_request(card: dict[str, Any], words: str) -> str:
    """The card in plain words, as the planner reads it, after anything the traveler wrote."""
    cities = ", ".join(
        f"{c['name']}" + (f" ({c['nights']} nights)" if c.get("nights") else "")
        for c in card["cities"]
    )
    parts = [f"Trip card: {cities}, in {card['country']}."]
    more = card.get("suggest_more")
    if more:
        span = more["min"] if more["min"] == more["max"] else f"{more['min']} to {more['max']}"
        parts.append(f"Suggest {span} more cities.")
    parts.append(
        f"From {card['start_date']} for {card['nights']} nights, {card['travelers']} traveler(s)."
    )
    if card.get("budget_amount") is not None:
        per = " per person" if card.get("budget_per") == "person" else " in total"
        parts.append(f"Budget {card['budget_amount']} {card.get('budget_currency') or ''}{per}.")
    if card.get("interests"):
        parts.append(f"Interests: {', '.join(card['interests'])}.")
    if card.get("pace"):
        parts.append(f"Pace: {card['pace']}.")
    if card.get("rides"):
        parts.append("Happy to pay for taxis, rideshares or public transport.")
    notes = " ".join(str(card.get("notes") or "").split())
    text_ = " ".join(parts)
    for extra in (notes, words):
        if extra:
            text_ += f"\n\n{extra}"
    return text_


async def _checked_choices(
    session: AsyncSession, trip_id: uuid.UUID, body: TripAnswer
) -> list[dict[str, Any]]:
    """The chosen cities with their names, after checking each was suggested for this trip or is
    a catalogue city in the trip's country (422 otherwise)."""
    trip = (
        await session.execute(
            text(
                "SELECT t.card->>'country' AS card_country,"
                " (SELECT s.travel->>'country' FROM trip_suggestions s WHERE s.trip_id = t.id"
                "  ORDER BY s.round DESC LIMIT 1) AS suggested_country"
                " FROM trips t WHERE t.id = :id"
            ),
            {"id": trip_id},
        )
    ).first()
    if trip is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such trip")
    country = trip.card_country or trip.suggested_country
    ids = [c.geonames_id for c in body.choices]
    rows = (
        await session.execute(
            text(
                "SELECT k.geonames_id, k.name, k.region, k.country,"
                " EXISTS (SELECT 1 FROM trip_suggestions s WHERE s.trip_id = :trip"
                "         AND s.geonames_id = k.geonames_id) AS suggested"
                " FROM city_catalog k WHERE k.geonames_id = ANY(:ids)"
            ),
            {"ids": ids, "trip": trip_id},
        )
    ).all()
    found = {r.geonames_id: r for r in rows}
    problems = [f"{i} isn't a known city" for i in ids if i not in found]
    problems += [
        f"{r.name} isn't in this trip's country"
        for r in rows
        if not r.suggested and country is not None and r.country != country
    ]
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(problems))
    await session.execute(
        text(
            "UPDATE trip_suggestions SET accepted = true WHERE trip_id = :trip"
            " AND geonames_id = ANY(:ids)"
        ),
        {"trip": trip_id, "ids": ids},
    )
    return [
        {
            "geonames_id": c.geonames_id,
            "name": found[c.geonames_id].name,
            "region": found[c.geonames_id].region,
            "country": found[c.geonames_id].country,
            "nights": c.nights,
        }
        for c in body.choices
    ]


STUCK_AFTER = timedelta(minutes=2)
STUCK_REASON = "interrupted: the planner stopped while working on this trip. Plan it again"


async def _recover_if_stuck(session: AsyncSession, trip: Any) -> bool:
    """Mark a queued or running trip failed when no live worker holds its job any more (and it's
    older than STUCK_AFTER, so a trip just queued isn't caught before its job exists)."""
    if trip.status not in ("queued", "running"):
        return False
    if datetime.now(UTC) - trip.created_at < STUCK_AFTER:
        return False
    alive = await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM procrastinate_jobs j"
            " LEFT JOIN procrastinate_workers w ON w.id = j.worker_id"
            " WHERE j.args->>'trip_id' = :id AND (j.status = 'todo'"
            "   OR (j.status = 'doing' AND w.last_heartbeat > now() - interval '2 minutes')))"
        ),
        {"id": str(trip.id)},
    )
    if alive:
        return False
    failed = await session.execute(
        text(
            "UPDATE trips SET status = 'failed', failure_reason = :reason, finished_at = now()"
            " WHERE id = :id AND status IN ('queued', 'running') RETURNING id"
        ),
        {"id": trip.id, "reason": STUCK_REASON},
    )
    if failed.first() is None:
        return False
    await session.execute(
        text(
            "INSERT INTO trip_events (trip_id, seq, event_type, payload)"
            " SELECT :id, COALESCE(max(seq), 0) + 1, 'failed', CAST(:payload AS jsonb)"
            " FROM trip_events WHERE trip_id = :id"
        ),
        {"id": trip.id, "payload": json.dumps({"detail": STUCK_REASON})},
    )
    await session.commit()
    return True


async def _legs(session: AsyncSession, trip_id: uuid.UUID, shown: _Shown) -> list[LegView]:
    rows = (
        await session.execute(
            text(
                "SELECT l.*, c.slug, c.name AS city_name, c.currency, c.snapshot_date"
                " FROM trip_legs l LEFT JOIN cities c ON c.id = l.city_id"
                " WHERE l.trip_id = :id ORDER BY l.sequence"
            ),
            {"id": trip_id},
        )
    ).all()
    return [
        LegView(
            sequence=r.sequence,
            name=r.name,
            city=None
            if r.slug is None
            else CityRef(
                slug=r.slug, name=r.city_name, currency=r.currency, snapshot_date=r.snapshot_date
            ),
            start_date=r.start_date,
            nights=r.nights,
            mode=r.mode,
            walking_times=r.walking_times,
            fallbacks=r.fallbacks,
            budget=shown.money(r.budget_minor, r.budget_currency),
            note=r.note,
        )
        for r in rows
    ]


async def _transfers(
    session: AsyncSession, trip_id: uuid.UUID, shown: _Shown
) -> list[TransferView]:
    rows = (
        await session.execute(
            text(
                "SELECT t.*, a.name AS from_name, b.name AS to_name FROM trip_transfers t"
                " JOIN trip_legs a ON a.trip_id = t.trip_id AND a.sequence = t.from_sequence"
                " JOIN trip_legs b ON b.trip_id = t.trip_id AND b.sequence = t.to_sequence"
                " WHERE t.trip_id = :id ORDER BY t.from_sequence"
            ),
            {"id": trip_id},
        )
    ).all()
    return [
        TransferView(
            from_sequence=r.from_sequence,
            to_sequence=r.to_sequence,
            from_name=r.from_name,
            to_name=r.to_name,
            date=r.travel_date,
            mode=r.mode,
            depart=r.depart,
            arrive=r.arrive,
            minutes=r.minutes,
            distance_km=r.distance_km,
            price=shown.money(r.price_minor, r.price_currency),
            estimated=r.estimated,
        )
        for r in rows
    ]


async def _suggestions(session: AsyncSession, trip: Any, shown: _Shown) -> SuggestionsView | None:
    rows = (
        await session.execute(
            text(
                "SELECT * FROM trip_suggestions WHERE trip_id = :id AND round ="
                " (SELECT max(round) FROM trip_suggestions WHERE trip_id = :id) ORDER BY score DESC"
            ),
            {"id": trip.id},
        )
    ).all()
    if not rows:
        return None
    slots = trip.open_slots or {}
    cities = []
    for r in rows:
        t = r.travel or {}
        price = None
        if t.get("price_usd") is not None:
            price = shown.money(int(Decimal(str(t["price_usd"])) * 100), "USD")
        cities.append(
            SuggestionView(
                geonames_id=r.geonames_id,
                name=r.name,
                region=t.get("region"),
                country=t.get("country"),
                reasons=r.reasons or "",
                nights=r.nights,
                travel=None
                if t.get("mode") is None
                else SuggestionTravel(
                    mode=t.get("mode"),
                    minutes=t.get("minutes"),
                    from_name=t.get("from_name") or "",
                    price=price,
                ),
                day_trip_from=t.get("day_trip_from"),
                loaded=bool(t.get("loaded")),
                matched=t.get("matched") or [],
                sources=t.get("sources") or [],
            )
        )
    return SuggestionsView(
        country=cities[0].country if cities else None,
        nights_left=int(slots.get("nights") or 0),
        min=int(slots.get("min") or 1),
        max=int(slots.get("max") or 1),
        cities=cities,
    )
