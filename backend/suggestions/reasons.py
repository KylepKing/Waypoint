"""One cheap model call that writes the suggestion cards' reasons (plan A15): per city, one or two
sentences and the nights it suggests, from the facts scoring found. The model may only reorder or
drop the cities it was given: an id not on the list is discarded. When the call fails (or the
trip's cap is reached), the cards keep their facts without the prose. Costs about a cent or less.
"""

import json
import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from backend.config import get_settings
from backend.llm.gateway import ChatClient, Ledger
from backend.suggestions.score import Suggestion

logger = logging.getLogger(__name__)

MAX_NIGHTS = 21
LEAD_CHARS = 600  # of each lead, in the prompt

SYSTEM = """You write short reasons for city suggestions in a travel planner.
You get the traveler's interests and up to 8 candidate cities with facts: Wikivoyage's lead \
paragraph, the travel from the trip's nearest city, whether it works as a day trip, and which \
interests its lead names.
For each city worth suggesting, write one or two plain sentences on why this traveler would enjoy \
it, using only the facts given (never invent places, events or prices), and the nights you'd \
suggest staying (0 nights is not allowed; use 1 for a day-trip city).
Return cities best first. You may drop cities that don't suit the traveler, but never add one: \
use only the geonames_id values given."""

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "cities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "geonames_id": {"type": "integer"},
                    "reasons": {"type": "string"},
                    "nights": {"type": "integer"},
                },
                "required": ["geonames_id", "reasons", "nights"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["cities"],
    "additionalProperties": False,
}


def write_reasons(
    llm: ChatClient, ledger: Ledger, suggestions: Sequence[Suggestion], interests: list[str]
) -> list[Suggestion]:
    """The suggestions in the model's order with its reasons and nights, unknown ids dropped. On
    any failure (the call, the cap, a malformed answer, nothing kept), the input unchanged."""
    if not suggestions:
        return []
    facts = {
        "interests": interests,
        "cities": [_facts(s) for s in suggestions],
    }
    try:
        result = llm.chat(
            model=get_settings().llm_model_cheap,
            messages=[
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps(facts, ensure_ascii=False)},
            ],
            purpose="suggest",
            ledger=ledger,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "suggestion_reasons", "strict": True, "schema": SCHEMA},
            },
            max_tokens=1500,
        )
        answer = json.loads(result.content or "")
        by_id = {s.geonames_id: s for s in suggestions}
        out: list[Suggestion] = []
        for item in answer["cities"]:
            known = by_id.pop(int(item["geonames_id"]), None)
            if known is None:  # not on the list, or a repeat
                continue
            nights = max(1, min(MAX_NIGHTS, int(item["nights"])))
            out.append(replace(known, reasons=str(item["reasons"]).strip(), nights=nights))
    except Exception as exc:  # the cards keep their facts
        logger.info("suggestion reasons failed: %s: %s", type(exc).__name__, exc)
        return list(suggestions)
    return out or list(suggestions)


def _facts(s: Suggestion) -> dict[str, Any]:
    travel = None
    if s.travel is not None:
        travel = {
            "from": s.from_name,
            "mode": s.travel.mode,
            "minutes": s.travel.minutes,
            "price_usd": str(s.travel.price_usd),
            "estimated": True,
        }
    return {
        "geonames_id": s.geonames_id,
        "name": s.name,
        "region": s.region,
        "lead": s.lead[:LEAD_CHARS],
        "travel": travel,
        "day_trip_from": s.day_trip_from,
        "matched_interests": s.matched,
        "suggested_nights": s.nights,
    }
