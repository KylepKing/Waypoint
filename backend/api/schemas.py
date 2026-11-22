"""Request and response models."""

import uuid
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, Field

TripStatus = Literal["queued", "running", "done", "failed"]


class HealthResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable", "not_migrated"]
    schema_revision: str | None = None


class TripCreate(BaseModel):
    request: str = Field(min_length=1, max_length=2000, description="The trip, in plain words")
    home_currency: str | None = Field(
        default=None,
        pattern="^[A-Z]{3}$",
        description="The traveler's own currency (ISO 4217), if they chose one; else detected",
    )


class HomeAmount(BaseModel):
    amount_minor: int
    currency: str  # the traveler's own (ISO 4217)
    display: str  # approximate, in whole units: "≈ $26"


class MoneyView(BaseModel):
    """An amount in its own currency, and its equivalent in the traveler's when that differs."""

    amount_minor: int  # in the currency's smallest unit
    currency: str  # ISO 4217
    display: str  # in the reader's locale: "€24.00"
    home: HomeAmount | None  # None when it's already the home currency, or there are no rates
    text: str  # ready to show: "€24.00 (≈ $26)"


class RatesNote(BaseModel):
    """Shown wherever converted amounts are: the rates' date and their source, as its terms ask."""

    rate_date: date
    attribution: str  # "Rates By Exchange Rate API"
    attribution_url: str


class TripAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=1000, description="The answer, in plain words")


class Clarification(BaseModel):
    question: str
    answer: str
    at: datetime


class TripAccepted(BaseModel):
    trip_id: uuid.UUID
    status: TripStatus


class TripConstraintsView(BaseModel):
    start_date: date
    nights: int
    travelers: int
    budget_minor: int | None  # in the currency's smallest unit (cents, yen, fils)
    budget_currency: str | None  # ISO 4217
    budget: MoneyView | None = None
    day_start: time
    day_end: time
    interests: list[str]
    lodging_prefs: list[str]
    must_include: list[str]
    must_avoid: list[str]


class PlaceRef(BaseModel):
    id: uuid.UUID
    name: str
    category: str
    lat: float
    lon: float
    description: str | None = None
    # Where the description comes from. Wikivoyage text is CC BY-SA: show its page link with it.
    description_source: Literal["wikivoyage", "osm"] | None = None
    description_source_url: str | None = None


class TripStopView(BaseModel):
    sequence: int
    place: PlaceRef
    arrival: time  # local clock time in the trip's city
    departure: time
    travel_minutes_from_previous: int | None
    meal: str | None
    verified: bool  # confirmed open, or its hours corrected, by a live check
    # A live check's warning, as a code for the interface to word: check before going.
    # hours_unconfirmed: no hours could be found; planned at typical hours for its kind of place
    flag: Literal["may_be_closed", "hours_may_have_changed", "hours_unconfirmed"] | None
    flag_sources: list[str]  # the pages behind the flag
    reasons: list[str] = []  # why retrieval picked it ("matched: jazz"), for evidence chips
    price: MoneyView | None = None  # per traveler, in the place's own currency, when known


class TripDayView(BaseModel):
    date: date
    hotel: PlaceRef | None
    stops: list[TripStopView]
    hotel_price_per_night: MoneyView | None = None  # per room, in the hotel's currency, when known


class CityRef(BaseModel):
    slug: str
    name: str
    currency: str  # ISO 4217: what its places' prices are in
    snapshot_date: date


class TripView(BaseModel):
    """The trip's full current state, for reconnects and direct loads."""

    id: uuid.UUID
    status: TripStatus
    request: str
    clarifications: list[Clarification] = []  # questions asked while planning, with their answers
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # Set once the job is done or failed:
    outcome: Literal["planned", "infeasible", "clarify", "unsupported_city"] | None
    mode: Literal["full", "degraded", "basic"]
    failure_reason: str | None
    home_currency: str | None  # the traveler's own (ISO 4217), when known
    fx_rate_date: date | None  # the exchange rates' date, if the plan converted prices
    # Real (routed), or estimated from distance: say so wherever times are shown. None without a
    # solved plan (basic mode, clarify).
    walking_times: Literal["real", "estimated"] | None = None
    # Present whenever an amount below shows a home-currency equivalent.
    rates: RatesNote | None = None
    fallbacks: list[str]  # each stage that fell back: agent, routing, travel_times, basic, ...
    question: str | None
    explanation: str | None  # in basic mode, the notice and the whole (unverified) itinerary
    binding_constraint: str | None
    city: CityRef | None
    constraints: TripConstraintsView | None
    days: list[TripDayView]
    last_event_seq: int  # resume the event stream after this with Last-Event-ID
