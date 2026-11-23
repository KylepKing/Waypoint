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
from typing import Any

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
    """Constraints from the parse stage's JSON (version 5: legs). Version 4's single city, region,
    country and place lists are still read, so recorded replies and fixtures keep working."""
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
    )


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
