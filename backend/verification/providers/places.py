"""Google Places API (New) Text Search: current business status and regular hours.

One request per place: the place's name and city as the query, biased to a small circle around its
coordinates. The top result counts only if it is the same place: within MATCH_RADIUS_M of ours and
a matching name (backend/names.py). Its status and hours become a `Finding` directly, with no
model involved, so there is nothing to inject into.

Billing: opening hours are an Enterprise-SKU field, so every lookup is billed at that rate; the
field mask asks for nothing more than it needs (and not `places.id`, which changes the SKU). Off
by default (DECISIONS.md decision 8); the per-build and monthly caps arrive with Phase 8b.
"""

import math
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

import httpx
from pydantic import ValidationError

from backend.config import get_settings
from backend.llm.extraction import Finding, HourWindow
from backend.llm.gateway import Ledger
from backend.names import name_score
from backend.verification.providers.base import (
    Cancelled,
    Evidence,
    PlaceToCheck,
    ProviderUnavailable,
    domain_of,
    never,
)

SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = (
    "places.displayName,places.businessStatus,places.location,places.googleMapsUri,"
    "places.regularOpeningHours"
)
BIAS_RADIUS_M = 300.0
MATCH_RADIUS_M = 250.0
MATCH_NAME_SCORE = 80.0
STATUS = {
    "OPERATIONAL": "open",
    "CLOSED_TEMPORARILY": "temporarily_closed",
    "CLOSED_PERMANENTLY": "permanently_closed",
}  # FUTURE_OPENING and BUSINESS_STATUS_UNSPECIFIED say nothing usable


@dataclass
class PlacesProvider:
    api_key: str
    client: httpx.Client = field(
        default_factory=lambda: httpx.Client(timeout=get_settings().verify_timeout_seconds)
    )
    name: str = "places"

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        body = {
            "textQuery": f"{place.name}, {place.city}",
            "locationBias": {
                "circle": {
                    "center": {"latitude": place.lat, "longitude": place.lon},
                    "radius": BIAS_RADIUS_M,
                }
            },
            "pageSize": 1,
        }
        headers = {"X-Goog-Api-Key": self.api_key, "X-Goog-FieldMask": FIELD_MASK}
        try:
            response = self.client.post(SEARCH_URL, json=body, headers=headers)
            response.raise_for_status()
            results = response.json().get("places") or []
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUnavailable(f"Places search failed: {type(exc).__name__}") from exc
        if not results or not _same_place(place, results[0]):
            return []
        finding = to_finding(results[0])
        if finding is None:
            return []
        url = results[0].get("googleMapsUri") or SEARCH_URL
        return [Evidence(place.place_id, finding, url, domain_of(url), "places_api", self.name)]


def to_finding(result: dict[str, Any]) -> Finding | None:
    """A Places result as a Finding, or None if it says nothing usable."""
    status = STATUS.get(result.get("businessStatus", ""))
    if status is None:
        return None
    hours = _windows(result.get("regularOpeningHours")) if status == "open" else None
    quote = f"Google Places: {result.get('businessStatus')}"
    descriptions = (result.get("regularOpeningHours") or {}).get("weekdayDescriptions") or []
    if hours and descriptions:
        quote = f"{quote}; {'; '.join(descriptions)}"
    try:
        return Finding(
            status=status,
            hours=hours or None,
            confidence="high",
            evidence_quote=quote[:200],
        )
    except ValidationError:
        return None


def _windows(opening_hours: dict[str, Any] | None) -> list[HourWindow]:
    """Google's periods (day 0 = Sunday) as weekly windows (weekday 0 = Monday). A period with
    no close is open around the clock."""
    windows = []
    for period in (opening_hours or {}).get("periods") or []:
        start, end = period.get("open") or {}, period.get("close")
        if "day" not in start:
            continue
        if end is None:  # always open: one open period at Sunday 00:00, no close
            return [HourWindow(weekday=d, opens=time(0), closes=time(0)) for d in range(7)]
        windows.append(
            HourWindow(
                weekday=(int(start["day"]) + 6) % 7,
                opens=time(int(start.get("hour", 0)), int(start.get("minute", 0))),
                closes=time(int(end.get("hour", 0)), int(end.get("minute", 0))),
            )
        )
    return windows


def _same_place(place: PlaceToCheck, result: dict[str, Any]) -> bool:
    location = result.get("location") or {}
    if "latitude" not in location or "longitude" not in location:
        return False
    far = _metres(place.lat, place.lon, location["latitude"], location["longitude"])
    found = (result.get("displayName") or {}).get("text") or ""
    return (
        far <= MATCH_RADIUS_M and name_score(place.name, found, adjacent=True) >= MATCH_NAME_SCORE
    )


def _metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))
