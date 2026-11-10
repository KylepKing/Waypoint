"""The Places provider against a fake Places API (httpx MockTransport): request shape, matching
the right place, and turning status and hours into a Finding."""

import json
from datetime import date, time
from typing import Any

import httpx
import pytest

from backend.llm.gateway import Ledger
from backend.verification.providers.base import PlaceToCheck, ProviderUnavailable
from backend.verification.providers.places import FIELD_MASK, PlacesProvider, to_finding

PLACE = PlaceToCheck("p1", "Harbour Museum", 10.0, 20.0, "Testville", "XX")
ON = date(2031, 6, 4)


def result(**overrides: Any) -> dict[str, Any]:
    return {
        "displayName": {"text": "Harbour Museum", "languageCode": "en"},
        "location": {"latitude": 10.0003, "longitude": 20.0},  # ~33 m away
        "businessStatus": "OPERATIONAL",
        "googleMapsUri": "https://maps.google.com/?cid=1",
        "regularOpeningHours": {
            "periods": [
                # Sunday 10-17, and Friday 18:00 to Saturday 02:00 (past midnight)
                {"open": {"day": 0, "hour": 10, "minute": 0}, "close": {"day": 0, "hour": 17}},
                {"open": {"day": 5, "hour": 18, "minute": 0}, "close": {"day": 6, "hour": 2}},
            ],
            "weekdayDescriptions": ["Sunday: 10:00 AM - 5:00 PM", "Friday: 6:00 PM - 2:00 AM"],
        },
        **overrides,
    }


def provider(*answers: Any) -> tuple[PlacesProvider, list[httpx.Request]]:
    sent: list[httpx.Request] = []
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        answer = queue.pop(0)
        if isinstance(answer, int):
            return httpx.Response(answer)
        return httpx.Response(200, json={"places": answer})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return PlacesProvider("test-key", client), sent


def test_request_asks_only_for_what_it_needs_near_the_place() -> None:
    places, sent = provider([result()])
    places.check(PLACE, ON, Ledger())
    (request,) = sent
    assert request.url == "https://places.googleapis.com/v1/places:searchText"
    assert request.headers["X-Goog-Api-Key"] == "test-key"
    assert request.headers["X-Goog-FieldMask"] == FIELD_MASK
    assert "places.id" not in FIELD_MASK  # would change the billing SKU
    body = json.loads(request.content)
    assert body["textQuery"] == "Harbour Museum, Testville" and body["pageSize"] == 1
    assert body["locationBias"]["circle"]["center"] == {"latitude": 10.0, "longitude": 20.0}


def test_open_place_hours_become_monday_based_windows() -> None:
    places, _ = provider([result()])
    (evidence,) = places.check(PLACE, ON, Ledger())
    assert evidence.source_kind == "places_api" and evidence.source_domain == "maps.google.com"
    finding = evidence.finding
    assert finding.status == "open" and finding.confidence == "high"
    windows = {(w.weekday, w.opens, w.closes) for w in finding.hours or []}
    # Google's day 0 is Sunday; ours is Monday. Friday's window runs past midnight.
    assert windows == {(6, time(10), time(17)), (4, time(18), time(2))}
    assert finding.evidence_quote.startswith("Google Places: OPERATIONAL; Sunday:")


def test_always_open_is_every_day_around_the_clock() -> None:
    always = {"periods": [{"open": {"day": 0, "hour": 0, "minute": 0}}]}
    finding = to_finding(result(regularOpeningHours=always))
    assert finding is not None and finding.hours is not None
    assert {(w.weekday, w.opens, w.closes) for w in finding.hours} == {
        (d, time(0), time(0)) for d in range(7)
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("CLOSED_TEMPORARILY", "temporarily_closed"),
        ("CLOSED_PERMANENTLY", "permanently_closed"),
        ("FUTURE_OPENING", None),
        ("BUSINESS_STATUS_UNSPECIFIED", None),
    ],
)
def test_closures_carry_no_hours(status: str, expected: str | None) -> None:
    finding = to_finding(result(businessStatus=status))
    assert (finding.status if finding else None) == expected
    if finding:
        assert finding.hours is None


@pytest.mark.parametrize(
    "found",
    [
        result(location={"latitude": 10.01, "longitude": 20.0}),  # ~1.1 km away
        result(displayName={"text": "Lantern Park Cafe"}),  # a different place nearby
        result(location={}),
    ],
)
def test_a_result_that_isnt_this_place_is_ignored(found: dict[str, Any]) -> None:
    places, _ = provider([found])
    assert places.check(PLACE, ON, Ledger()) == []


def test_nothing_found_is_no_evidence() -> None:
    places, _ = provider([])
    assert places.check(PLACE, ON, Ledger()) == []


@pytest.mark.parametrize("status", [403, 429, 500])
def test_service_errors_are_provider_failures(status: int) -> None:
    places, _ = provider(status)
    with pytest.raises(ProviderUnavailable):
        places.check(PLACE, ON, Ledger())
