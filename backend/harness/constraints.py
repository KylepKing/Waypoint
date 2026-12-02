"""TripConstraints, and parsing a plain-English request into them (spec: structured constraints).

The parse stage asks the model for this shape, validates it with Pydantic, and on a validation
error retries once with the error text appended. Two failures mean the request is ambiguous, so
it asks the traveler a clarifying question instead of guessing. The model can also ask outright,
when something essential (where, when) is missing.

A budget is an amount plus the currency the traveler named, as an ISO 4217 code (DECISIONS.md
decision 9). When they gave only a number, the currency is left unset here and filled in once the
city is known (`with_budget_currency`): the traveler's home currency if known, else the
destination's.

A trip is an ordered list of legs (decision 13): one city each, with its nights and the places
to include or avoid there. A single-city trip has one leg, and its top-level city, region,
country and place lists are that leg's, so code written for one city reads it unchanged. A
traveler who wants cities suggested ("Tokyo and Osaka plus two or three more") gives open slots.
"""

import json
import re
from datetime import date, time
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from backend.config import get_settings
from backend.harness import prompts
from backend.llm.gateway import ChatClient, Ledger
from backend.money import Money, is_currency

MAX_LEGS = 5
MAX_NIGHTS = 21  # the whole trip (decision 10, answer 4)
LEG_MAX_NIGHTS = 14


class LegRequest(BaseModel):
    """One city of the trip, as asked. `nights` None: not said, shared out by the planner."""

    city: str
    region: str | None = None
    country: str | None = None
    nights: int | None = Field(default=None, ge=1, le=LEG_MAX_NIGHTS)
    must_include: list[str] = []
    must_avoid: list[str] = []
    geonames_id: int | None = None  # the catalogue city, when the trip card named it


class OpenSlots(BaseModel):
    """How many more cities the traveler wants suggested."""

    min: int = Field(ge=1, le=MAX_LEGS - 1)
    max: int = Field(ge=1, le=MAX_LEGS - 1)

    @model_validator(mode="after")
    def _order(self) -> "OpenSlots":
        if self.min > self.max:
            raise ValueError("open_slots.min must not exceed open_slots.max")
        return self


Pace = Literal["relaxed", "balanced", "packed"]
# Stops a day, meals included, at each pace (decision 13: a lax trip has fewer than 8).
PACE_STOPS: dict[str, int] = {"relaxed": 5, "balanced": 8, "packed": 11}


class FreeBlock(BaseModel):
    """A time of day the traveler keeps free, every day of the trip."""

    start: time
    end: time

    @model_validator(mode="after")
    def _order(self) -> "FreeBlock":
        if self.start >= self.end:
            raise ValueError("a free block must start before it ends")
        return self


class TripConstraints(BaseModel):
    city: str
    region: str | None = None  # "Maine", if the traveler said which
    country: str | None = None  # ISO 3166-1 alpha-2, if they said which or the region tells
    start_date: date
    nights: int = Field(ge=1, le=MAX_NIGHTS)
    travelers: int = Field(default=1, ge=1, le=12)
    budget_amount: Decimal | None = Field(default=None, ge=0)  # in major units, as stated
    budget_currency: str | None = None  # ISO 4217; None until known
    interests: list[str] = []
    lodging_prefs: list[str] = []
    day_start: time = time(9, 0)
    day_end: time = time(22, 0)
    must_include: list[str] = []
    must_avoid: list[str] = []
    # Every city in order; empty means the one city above (filled in by the validator).
    legs: list[LegRequest] = []
    open_slots: OpenSlots | None = None
    pace: Pace | None = None  # None: not said (planned as balanced)
    free_blocks: list[FreeBlock] = []
    # Nights out: how many (None: not said; 0: none) and until when (None: not said).
    nightlife_nights: int | None = Field(default=None, ge=0, le=MAX_NIGHTS)
    nightlife_until: time | None = None
    rides: bool = False  # willing to pay for taxis or rideshares, from the budget

    @model_validator(mode="after")
    def _day_window(self) -> "TripConstraints":
        if self.day_start >= self.day_end:
            raise ValueError("day_start must be before day_end")
        if not self.legs:
            self.legs = [
                LegRequest(
                    city=self.city,
                    region=self.region,
                    country=self.country,
                    nights=self.nights,
                    must_include=self.must_include,
                    must_avoid=self.must_avoid,
                )
            ]
        if len(self.legs) + (self.open_slots.min if self.open_slots else 0) > MAX_LEGS:
            raise ValueError(f"a trip has at most {MAX_LEGS} cities")
        given = sum(leg.nights or 0 for leg in self.legs)
        unsaid = sum(1 for leg in self.legs if leg.nights is None)
        if given > self.nights or (given + unsaid > self.nights and not self.open_slots):
            raise ValueError(
                f"the cities' nights ({given}) don't fit in the trip's {self.nights} nights"
            )
        if not self.open_slots and unsaid == 0 and given != self.nights:
            raise ValueError(f"the cities' nights add up to {given}, not {self.nights}")
        if len(self.legs) == 1 and not self.open_slots and self.nights > LEG_MAX_NIGHTS:
            raise ValueError(f"one city can have at most {LEG_MAX_NIGHTS} nights")
        if self.budget_currency is not None and not is_currency(self.budget_currency):
            raise ValueError(
                f"budget_currency must be an ISO 4217 code, not {self.budget_currency!r}"
            )
        return self

    @property
    def budget(self) -> Money | None:
        """The budget as money, once its currency is known."""
        if self.budget_amount is None or self.budget_currency is None:
            return None
        return Money.of(self.budget_amount, self.budget_currency)

    def with_budget_currency(self, currency: str) -> "TripConstraints":
        """A budget given without a currency is in `currency`. Unchanged otherwise."""
        if self.budget_amount is None or self.budget_currency is not None:
            return self
        return self.model_copy(update={"budget_currency": currency})

    @property
    def max_stops(self) -> int:
        return PACE_STOPS[self.pace or "balanced"]

    @property
    def multi_city(self) -> bool:
        return len(self.legs) > 1 or self.open_slots is not None

    def for_leg(
        self, leg: LegRequest, start: date, nights: int, budget: Money | None
    ) -> "TripConstraints":
        """The constraints one leg is planned with: its city, dates, places and budget share, and
        the trip's travelers, interests, lodging preferences and day window."""
        return TripConstraints(
            city=leg.city,
            region=leg.region,
            country=leg.country,
            start_date=start,
            nights=nights,
            travelers=self.travelers,
            budget_amount=None if budget is None else budget.amount,
            budget_currency=None if budget is None else budget.currency,
            interests=self.interests,
            lodging_prefs=self.lodging_prefs,
            day_start=self.day_start,
            day_end=self.day_end,
            must_include=leg.must_include,
            must_avoid=leg.must_avoid,
            legs=[leg.model_copy(update={"nights": nights})],
            pace=self.pace,
            free_blocks=self.free_blocks,
            nightlife_nights=self.leg_nightlife(start, nights),
            nightlife_until=self.nightlife_until,
            rides=self.rides,
        )

    def leg_nightlife(self, start: date, nights: int) -> int | None:
        """The nights out that fall in a leg: the trip's nights out spread evenly over the trip,
        so each leg gets its share."""
        if self.nightlife_nights is None:
            return None
        offset = (start - self.start_date).days
        return sum(
            1
            for d in going_out_days(self.nights, self.nightlife_nights)
            if offset <= d < offset + nights
        )

    def leg_nights(self, extra: int = 0) -> list[int]:
        """Each leg's nights: as said, and the rest shared evenly between the legs that didn't
        say (earlier legs get any odd night). `extra` legs added later share the rest too."""
        given = sum(leg.nights or 0 for leg in self.legs)
        unsaid = [i for i, leg in enumerate(self.legs) if leg.nights is None]
        sharing = len(unsaid) + extra
        rest = max(0, self.nights - given)
        each, odd = divmod(rest, sharing) if sharing else (0, 0)
        nights = [leg.nights or 0 for leg in self.legs]
        for n, i in enumerate(unsaid):
            nights[i] = each + (1 if n < odd else 0)
        return nights


def going_out_days(nights: int, going_out: int) -> list[int]:
    """Which of a trip's evenings (0 = the first) to go out on: `going_out` of them, spread
    evenly, ending on the last night rather than the first."""
    going_out = max(0, min(going_out, nights))
    if going_out == 0:
        return []
    step = nights / going_out
    return sorted({min(nights - 1, int(nights - 1 - i * step)) for i in range(going_out)})


class ClarificationNeeded(Exception):
    """The request can't be planned as written; `question` is what to ask the traveler."""

    def __init__(self, question: str):
        super().__init__(question)
        self.question = question


_STRING_LIST = {"type": "array", "items": {"type": "string"}}
_LEG_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "city": {"type": "string"},
        "region": {"type": ["string", "null"]},
        "country": {"type": ["string", "null"]},
        "nights": {"type": ["integer", "null"]},
        "must_include": _STRING_LIST,
        "must_avoid": _STRING_LIST,
    },
    "additionalProperties": False,
}
_LEG_SCHEMA["required"] = list(_LEG_SCHEMA["properties"])
_SLOTS_SCHEMA: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {"min": {"type": "integer"}, "max": {"type": "integer"}},
    "required": ["min", "max"],
    "additionalProperties": False,
}
_BLOCK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"start": {"type": "string"}, "end": {"type": "string"}},
    "required": ["start", "end"],
    "additionalProperties": False,
}
PARSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "clarify"]},
        "question": {"type": "string"},
        "legs": {"type": "array", "items": _LEG_SCHEMA},
        "open_slots": _SLOTS_SCHEMA,
        "start_date": {"type": "string"},
        "nights": {"type": "integer"},
        "travelers": {"type": "integer"},
        "budget_amount": {"type": ["number", "null"]},
        "budget_currency": {"type": ["string", "null"]},
        "interests": _STRING_LIST,
        "lodging_prefs": _STRING_LIST,
        "day_start": {"type": "string"},
        "day_end": {"type": "string"},
        # An enum can't share a ["string", "null"] type in strict schemas: one branch each.
        "pace": {
            "anyOf": [
                {"type": "string", "enum": ["relaxed", "balanced", "packed"]},
                {"type": "null"},
            ]
        },
        "free_blocks": {"type": "array", "items": _BLOCK_SCHEMA},
        "nightlife_nights": {"type": ["integer", "null"]},
        "nightlife_until": {"type": ["string", "null"]},
        "rides": {"type": "boolean"},
    },
    "additionalProperties": False,
}
PARSE_SCHEMA["required"] = list(PARSE_SCHEMA["properties"])


def parse_request(
    text: str,
    llm: ChatClient,
    ledger: Ledger,
    *,
    today: date,
    cities: list[str],
) -> TripConstraints:
    """Constraints for `text`, or ClarificationNeeded. At most two model calls."""
    prompt = prompts.load("parse")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": prompt.render(today=today, cities=", ".join(cities))},
        {"role": "user", "content": text},
    ]
    error = ""
    for _attempt in range(2):
        result = llm.chat(
            model=get_settings().llm_model_primary,
            messages=messages,
            purpose="parse",
            ledger=ledger,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "trip_constraints", "strict": True, "schema": PARSE_SCHEMA},
            },
            max_tokens=1000,
        )
        raw = result.content or ""
        try:
            data = json.loads(raw)
            if data.get("status") == "clarify":
                raise ClarificationNeeded(data.get("question") or "Could you tell me more?")
            return days_rule(text, to_constraints(data))
        except (ValueError, KeyError, TypeError) as exc:  # includes ValidationError, JSON errors
            error = _describe(exc)
            messages += [
                {"role": "assistant", "content": raw},
                {
                    "role": "user",
                    "content": f"That answer failed validation: {error}\nReturn corrected JSON.",
                },
            ]
    raise ClarificationNeeded(
        "I couldn't work out the trip details from that. Could you say where you're going, "
        f"when, and for how many nights? (Problem: {error})"
    )


def to_constraints(data: dict[str, Any]) -> TripConstraints:
    """Constraints from the parse stage's JSON (version 6: pace, free time, nightlife, rides;
    version 5: legs). Version 4's single city, region, country and place lists are still read,
    and fields an older version lacks take their defaults, so recorded replies and fixtures keep
    working."""
    budget = data.get("budget_amount")
    currency = data.get("budget_currency")
    if "legs" in data:
        legs = [_leg(leg) for leg in data["legs"]]
        if not legs:
            raise ValueError("legs: at least one city is needed")
    else:
        legs = [
            _leg(
                {
                    "city": data["city"],
                    "region": data.get("region"),
                    "country": data.get("country"),
                    "nights": data["nights"],
                    "must_include": data.get("must_include", []),
                    "must_avoid": data.get("must_avoid", []),
                }
            )
        ]
    slots = data.get("open_slots")
    first = legs[0]
    return TripConstraints(
        city=first.city,
        region=first.region,
        country=first.country,
        legs=legs,
        open_slots=None if not slots else OpenSlots(min=slots["min"], max=slots["max"]),
        start_date=date.fromisoformat(data["start_date"]),
        nights=data["nights"],
        travelers=data["travelers"],
        budget_amount=None if budget is None else Decimal(str(budget)),
        budget_currency=None if budget is None or not currency else str(currency).strip().upper(),
        interests=[s.strip() for s in data["interests"] if s.strip()],
        lodging_prefs=[s.strip() for s in data["lodging_prefs"] if s.strip()],
        day_start=time.fromisoformat(data["day_start"]),
        day_end=time.fromisoformat(data["day_end"]),
        must_include=first.must_include,
        must_avoid=first.must_avoid,
        pace=data.get("pace") or None,
        free_blocks=[
            FreeBlock(start=time.fromisoformat(b["start"]), end=_clock_end(b["end"]))
            for b in data.get("free_blocks") or []
        ],
        nightlife_nights=data.get("nightlife_nights"),
        nightlife_until=(
            _clock_end(data["nightlife_until"]) if data.get("nightlife_until") else None
        ),
        rides=bool(data.get("rides", False)),
    )


def _clock_end(value: str) -> time:
    """An end time; "24:00" (or "00:00", midnight) is the last minute of the day."""
    if value.strip() in ("24:00", "00:00"):
        return time(23, 59)
    return time.fromisoformat(value)


def _leg(data: dict[str, Any]) -> LegRequest:
    return LegRequest(
        city=str(data["city"]).strip(),
        region=(data.get("region") or "").strip() or None,
        country=_country(data.get("country")),
        nights=data.get("nights"),
        must_include=[s.strip() for s in data.get("must_include", []) if s.strip()],
        must_avoid=[s.strip() for s in data.get("must_avoid", []) if s.strip()],
    )


_DAYS = re.compile(r"\b(\d{1,2})[ -]?days?\b", re.IGNORECASE)


def days_rule(text: str, c: TripConstraints) -> TripConstraints:
    """ "6 days in Tokyo" is 5 nights. The model read it both ways (decision 13, finding 10), so
    the rule is applied here: when the request counts days, never nights, and a one-city trip came
    back with that many nights, it has one night fewer."""
    if "night" in text.lower() or c.multi_city:
        return c
    counts = {int(m.group(1)) for m in _DAYS.finditer(text)}
    if len(counts) != 1 or (days := counts.pop()) < 2 or c.nights != days:
        return c
    leg = c.legs[0].model_copy(update={"nights": days - 1})
    return c.model_copy(update={"nights": days - 1, "legs": [leg]})


def _country(value: Any) -> str | None:
    """An ISO alpha-2 code, or None: anything else is ignored rather than failing the request."""
    code = str(value or "").strip().upper()
    return code if len(code) == 2 and code.isascii() and code.isalpha() else None


def _describe(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
    return f"{type(exc).__name__}: {exc}"
