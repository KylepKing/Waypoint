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


class TripAccepted(BaseModel):
    trip_id: uuid.UUID
    status: TripStatus


class TripConstraintsView(BaseModel):
    start_date: date
    nights: int
    travelers: int
    budget_minor: int | None  # in the currency's smallest unit (cents, yen, fils)
    budget_currency: str | None  # ISO 4217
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


class TripStopView(BaseModel):
    sequence: int
    place: PlaceRef
    arrival: time  # local clock time in the trip's city
    departure: time
    travel_minutes_from_previous: int | None
    meal: str | None
    verified: bool  # confirmed open, or its hours corrected, by a live check
    # A live check's warning, as a code for the interface to word: check before going.
    flag: Literal["may_be_closed", "hours_may_have_changed"] | None
    flag_sources: list[str]  # the pages behind the flag


class TripDayView(BaseModel):
    date: date
    hotel: PlaceRef | None
    stops: list[TripStopView]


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
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # Set once the job is done or failed:
    outcome: Literal["planned", "infeasible", "clarify", "unsupported_city"] | None
    mode: Literal["full", "degraded", "basic"]
    failure_reason: str | None
    home_currency: str | None  # the traveler's own (ISO 4217), when known
    fx_rate_date: date | None  # the exchange rates' date, if the plan converted prices
    fallbacks: list[str]  # each stage that fell back: agent, routing, travel_times, basic, ...
    question: str | None
    explanation: str | None  # in basic mode, the notice and the whole (unverified) itinerary
    binding_constraint: str | None
    city: CityRef | None
    constraints: TripConstraintsView | None
    days: list[TripDayView]
    last_event_seq: int  # resume the event stream after this with Last-Event-ID
