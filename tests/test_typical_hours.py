"""Typical hours for places with none, and when a place counts as having none (8b.5); and when a
web lookup for such a place has read enough."""

from datetime import date, time

from backend.llm.extraction import Finding, HourWindow
from backend.pipeline.parse_hours import ExceptionRow, TimeSpan, WeeklyRow
from backend.retrieval.candidates import _no_hours_on
from backend.retrieval.repository import PlaceHours
from backend.retrieval.typical_hours import typical_weekly
from backend.verification.providers.base import Evidence, SourceKind
from backend.verification.providers.web import settled

WED, THU = date(2031, 6, 4), date(2031, 6, 5)
HOURS = [HourWindow(weekday=2, opens=time(9), closes=time(17))]


def test_typical_hours_cover_every_day_and_skip_hotels() -> None:
    restaurant = typical_weekly("restaurant")
    assert {r.weekday for r in restaurant} == set(range(7))
    assert {(r.span.opens, r.span.closes) for r in restaurant} == {
        (time(12), time(14, 30)),
        (time(19), time(21, 30)),
    }
    assert typical_weekly("hotel") == []


def test_a_place_has_no_hours_unless_weekly_rows_or_exceptions_settle_every_date() -> None:
    assert _no_hours_on(None, [WED])
    weekly = WeeklyRow(2, TimeSpan(time(9), time(17), False), None, None)
    assert not _no_hours_on(PlaceHours(weekly=[weekly]), [WED])
    closed_wed = PlaceHours(exceptions=[ExceptionRow(WED, None)])
    assert not _no_hours_on(closed_wed, [WED])  # a verified closure settles it
    assert _no_hours_on(closed_wed, [WED, THU])  # Thursday is still unknown


def ev(
    domain: str, *, hours: bool, kind: SourceKind = "web", confidence: str = "medium"
) -> Evidence:
    finding = Finding.model_validate(
        {
            "status": "open",
            "confidence": confidence,
            "hours": [h.model_dump() for h in HOURS] if hours else None,
            "evidence_quote": "quote",
        }
    )
    return Evidence("p", finding, f"https://{domain}/", domain, kind, "web")


def test_a_place_without_hours_keeps_reading_until_hours_can_be_kept() -> None:
    assert settled([ev("a.example", hours=False)])  # usually "open" is enough
    assert not settled([ev("a.example", hours=False)], needs_hours=True)
    assert not settled([ev("a.example", hours=True)], needs_hours=True)  # one site isn't enough
    assert settled([ev("a.example", hours=True), ev("b.example", hours=True)], needs_hours=True)
    own = ev("own.example", hours=True, kind="own_site", confidence="high")
    assert settled([own], needs_hours=True)
