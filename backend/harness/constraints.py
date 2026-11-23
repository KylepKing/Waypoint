"""TripConstraints, and parsing a plain-English request into them (spec: structured constraints).

The parse stage asks the model for this shape, validates it with Pydantic, and on a validation
error retries once with the error text appended. Two failures mean the request is ambiguous, so
it asks the traveler a clarifying question instead of guessing. The model can also ask outright,
when something essential (where, when) is missing.

A budget is an amount plus the currency the traveler named, as an ISO 4217 code (DECISIONS.md
decision 9). When they gave only a number, the currency is left unset here and filled in once the
city is known (`with_budget_currency`): the traveler's home currency if known, else the
destination's.
"""

import json
from datetime import date, time
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator

from backend.config import get_settings
from backend.harness import prompts
from backend.llm.gateway import ChatClient, Ledger
from backend.money import Money, is_currency


class TripConstraints(BaseModel):
    city: str
    region: str | None = None  # "Maine", if the traveler said which
    country: str | None = None  # ISO 3166-1 alpha-2, if they said which or the region tells
    start_date: date
    nights: int = Field(ge=1, le=14)
    travelers: int = Field(default=1, ge=1, le=12)
    budget_amount: Decimal | None = Field(default=None, ge=0)  # in major units, as stated
    budget_currency: str | None = None  # ISO 4217; None until known
    interests: list[str] = []
    lodging_prefs: list[str] = []
    day_start: time = time(9, 0)
    day_end: time = time(22, 0)
    must_include: list[str] = []
    must_avoid: list[str] = []

    @model_validator(mode="after")
    def _day_window(self) -> "TripConstraints":
        if self.day_start >= self.day_end:
            raise ValueError("day_start must be before day_end")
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


class ClarificationNeeded(Exception):
    """The request can't be planned as written; `question` is what to ask the traveler."""

    def __init__(self, question: str):
        super().__init__(question)
        self.question = question


_STRING_LIST = {"type": "array", "items": {"type": "string"}}
PARSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "clarify"]},
        "question": {"type": "string"},
        "city": {"type": "string"},
        "region": {"type": ["string", "null"]},
        "country": {"type": ["string", "null"]},
        "start_date": {"type": "string"},
        "nights": {"type": "integer"},
        "travelers": {"type": "integer"},
        "budget_amount": {"type": ["number", "null"]},
        "budget_currency": {"type": ["string", "null"]},
        "interests": _STRING_LIST,
        "lodging_prefs": _STRING_LIST,
        "day_start": {"type": "string"},
        "day_end": {"type": "string"},
        "must_include": _STRING_LIST,
        "must_avoid": _STRING_LIST,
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
            return to_constraints(data)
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
    budget = data.get("budget_amount")
    currency = data.get("budget_currency")
    return TripConstraints(
        city=data["city"].strip(),
        region=(data.get("region") or "").strip() or None,
        country=_country(data.get("country")),
        start_date=date.fromisoformat(data["start_date"]),
        nights=data["nights"],
        travelers=data["travelers"],
        budget_amount=None if budget is None else Decimal(str(budget)),
        budget_currency=None if budget is None or not currency else str(currency).strip().upper(),
        interests=[s.strip() for s in data["interests"] if s.strip()],
        lodging_prefs=[s.strip() for s in data["lodging_prefs"] if s.strip()],
        day_start=time.fromisoformat(data["day_start"]),
        day_end=time.fromisoformat(data["day_end"]),
        must_include=[s.strip() for s in data["must_include"] if s.strip()],
        must_avoid=[s.strip() for s in data["must_avoid"] if s.strip()],
    )


def _country(value: Any) -> str | None:
    """An ISO alpha-2 code, or None: anything else is ignored rather than failing the request."""
    code = str(value or "").strip().upper()
    return code if len(code) == 2 and code.isascii() and code.isalpha() else None


def _describe(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
    return f"{type(exc).__name__}: {exc}"
