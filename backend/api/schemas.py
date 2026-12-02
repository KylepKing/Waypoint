"""Request and response models."""

import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

TripStatus = Literal["queued", "running", "done", "failed"]


class HealthResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unreachable", "not_migrated"]
    schema_revision: str | None = None


class CardCity(BaseModel):
    geonames_id: int  # a city of the catalogue (GET /places/search)
    nights: int | None = Field(default=None, ge=1, le=14)  # None: shared out by the planner


class SuggestMore(BaseModel):
    min: int = Field(ge=1, le=4)
    max: int = Field(ge=1, le=4)

    @model_validator(mode="after")
    def _order(self) -> "SuggestMore":
        if self.min > self.max:
            raise ValueError("suggest_more.min must not exceed max")
        return self


class TripCard(BaseModel):
    """The trip card (decision 13): the destination picked from the catalogue, and the basics."""

    country: str = Field(min_length=2, max_length=2)  # ISO 3166-1 alpha-2
    cities: list[CardCity] = Field(min_length=1, max_length=5)
    suggest_more: SuggestMore | None = None  # cities for Waypoint to suggest
    start_date: date
    nights: int = Field(ge=1, le=21)
    travelers: int = Field(default=1, ge=1, le=12)
    budget_amount: Decimal | None = Field(default=None, ge=0)
    budget_currency: str | None = Field(default=None, min_length=3, max_length=3)
    budget_per: Literal["total", "person"] = "total"
    interests: list[str] = Field(default=[], max_length=20)
    notes: str = Field(default="", max_length=1000)
    # How full the days are: relaxed (about 5 stops a day), balanced (8) or packed (11). None:
    # read from the notes, else balanced.
    pace: Literal["relaxed", "balanced", "packed"] | None = None
    rides: bool = False  # willing to pay for taxis or rideshares, out of the budget

    @model_validator(mode="after")
    def _fits(self) -> "TripCard":
        given = sum(c.nights or 0 for c in self.cities)
        if given > self.nights:
            raise ValueError(f"the cities' nights ({given}) exceed the trip's {self.nights}")
        more = self.suggest_more.min if self.suggest_more else 0
        if len(self.cities) + more > 5:
            raise ValueError("a trip has at most 5 cities")
        if len({c.geonames_id for c in self.cities}) != len(self.cities):
            raise ValueError("a city is listed twice")
        return self


class TripCreate(BaseModel):
    request: str = Field(default="", max_length=2000, description="The trip, in plain words")
    card: TripCard | None = None  # the trip card's fields; then `request` is optional
    # Thorough planning: an AI agent chooses the searches (costs more to run; free during the
    # beta, part of a paid plan later). False: standard, the default.
    agent: bool = False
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
    answer: str = Field(default="", max_length=1000, description="The answer, in plain words")
    # Suggested cities the traveler chose (decision 13), for a trip waiting at "suggest".
    choices: list[CardCity] = Field(default=[], max_length=4)

    @model_validator(mode="after")
    def _something(self) -> "TripAnswer":
        if not self.answer.strip() and not self.choices:
            raise ValueError("send an answer or choices")
        return self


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
    # How the traveler gets here: on foot, by a ride (taxi or rideshare) or public transport.
    travel_mode: Literal["walk", "ride", "transit"] = "walk"
    # For a walk over 15 minutes, or a planned ride: the ride's estimated time and fare (per car).
    ride: "RideView | None" = None
    # Public transport there, from the city's timetables: taken, or offered for a long walk.
    transit: "TransitView | None" = None


class RideView(BaseModel):
    minutes: int
    price: MoneyView | None


class TransitView(BaseModel):
    minutes: int  # door to door, walks to and from the stops included
    leave_at: time | None  # when to set off, local
    summary: str  # "Streetcar 12, then Bus 57"
    fare: MoneyView | None  # a typical fare per boarding, per traveler: an estimate
    source: str | None  # the timetables' publishers (attribution)


class TripDayView(BaseModel):
    date: date
    leg_sequence: int | None = None  # which leg (city) the day belongs to (decision 13)
    hotel: PlaceRef | None
    stops: list[TripStopView]
    hotel_price_per_night: MoneyView | None = None  # per room, in the hotel's currency, when known


class CityRef(BaseModel):
    slug: str
    name: str
    currency: str  # ISO 4217: what its places' prices are in
    snapshot_date: date


class LegView(BaseModel):
    """One city of the trip (decision 13). A one-city trip has one."""

    sequence: int
    name: str  # as the traveler gave it
    city: CityRef | None  # once resolved
    start_date: date
    nights: int
    mode: Literal["full", "degraded", "basic"]
    walking_times: Literal["real", "estimated"] | None
    fallbacks: list[str]
    budget: MoneyView | None  # its share of the trip budget
    note: str | None  # a basic itinerary, when the leg couldn't be planned


class TransferView(BaseModel):
    """Getting from one city to the next: an estimate, never a booking."""

    from_sequence: int
    to_sequence: int
    from_name: str
    to_name: str
    date: date
    mode: str  # rail, bus, car, ferry, flight
    depart: time  # local clock time where it leaves
    arrive: time  # local clock time where it arrives
    minutes: int  # door to door
    distance_km: float
    price: MoneyView | None  # per traveler
    estimated: bool


class SuggestionTravel(BaseModel):
    mode: str | None
    minutes: int | None
    from_name: str
    price: MoneyView | None  # per traveler, estimated


class SuggestionView(BaseModel):
    geonames_id: int
    name: str
    region: str | None
    country: str | None
    reasons: str
    nights: int  # suggested
    travel: SuggestionTravel | None
    day_trip_from: str | None  # close enough to visit from that city instead
    loaded: bool  # already mapped: planning it needs no build
    matched: list[str]  # the traveler's interests it matches
    sources: list[str]


class SuggestionsView(BaseModel):
    country: str | None
    nights_left: int
    min: int
    max: int
    cities: list[SuggestionView]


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
    outcome: Literal["planned", "infeasible", "clarify", "suggest", "unsupported_city"] | None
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
    legs: list[LegView] = []  # every city in order (decision 13); a one-city trip has one
    transfers: list[TransferView] = []
    suggestions: SuggestionsView | None = None  # for outcome "suggest"
    card: dict[str, Any] | None = None  # the trip card's fields, when it came from the card
    agent: bool = False  # thorough planning, as the traveler chose
    # Quick answers offered with a question about the traveler's preferences.
    question_options: dict[str, list[str]] | None = None
    last_event_seq: int  # resume the event stream after this with Last-Event-ID
