"""Hours for places we have none for (8b.5): looked up before solving, kept as the place's own when
corroborated, remembered when nothing is found, and otherwise planned at typical hours, flagged.
Real database and solver, scripted model, fake provider."""

from dataclasses import dataclass, field
from datetime import date, time
from typing import Any

import psycopg

from backend.breaker import CircuitBreaker
from backend.harness.orchestrator import plan_request
from backend.harness.verify import VerifyStage
from backend.llm.extraction import Finding, HourWindow
from backend.llm.gateway import Ledger
from backend.retrieval.queries import PlaceQuery
from backend.retrieval.repository import PlaceRepository
from backend.verification.providers.base import (
    Cancelled,
    Evidence,
    PlaceToCheck,
    SourceKind,
    never,
)
from backend.verification.reconciler import reconcile
from backend.verification.verifier import EvidenceCache, Verifier
from tests.integration.test_orchestrator import REQUEST
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_reconciler import DATES, ev, exceptions, logged
from tests.integration.test_solver_input import straight_line_times
from tests.integration.test_verification_stage import OPEN, planned, script

ELEVEN_TO_TEN = [HourWindow(weekday=d, opens=time(11), closes=time(22)) for d in range(7)]
WITH_HOURS = Finding(
    status="open", confidence="high", hours=ELEVEN_TO_TEN, evidence_quote="Daily 11-22"
)


def without_hours(conn: psycopg.Connection[Any], city: dict[str, str]) -> str:
    """Gumbo Kitchen, with its OSM hours removed, in a city built on demand."""
    kitchen = city["Gumbo Kitchen"]
    conn.execute("DELETE FROM opening_hours WHERE place_id = %s", (kitchen,))
    conn.execute("UPDATE cities SET kind = 'on_demand' WHERE slug = 'lakeside'")
    return kitchen


def kept(conn: psycopg.Connection[Any], place_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT weekday, opens, closes, source, verification_id IS NOT NULL FROM opening_hours"
        " WHERE place_id = %s ORDER BY weekday, opens",
        (place_id,),
    ).fetchall()


# --- the reconciler --------------------------------------------------------------------------


def test_hours_the_venues_own_site_gives_are_kept_as_the_places_own(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    own = ev(kitchen, "open", "gumbo.example", kind="own_site", confidence="high",
             hours=ELEVEN_TO_TEN)  # fmt: skip
    result = reconcile(conn, {kitchen: [own]}, candidates=[kitchen], dates=DATES)
    assert result.places[kitchen].state == "found"
    assert kept(conn, kitchen) == [(d, time(11), time(22), "verification", True) for d in range(7)]
    assert exceptions(conn, kitchen) == []
    assert logged(conn, kitchen) == [("gumbo.example", "open", True)]
    assert len(PlaceRepository(conn).hours([kitchen])[kitchen].weekly) == 7


def test_one_third_party_page_isnt_enough_but_two_agreeing_are(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    one = [ev(kitchen, "open", "guide.example", hours=ELEVEN_TO_TEN)]
    assert (
        reconcile(conn, {kitchen: one}, candidates=[kitchen], dates=DATES).places[kitchen].state
        == "verified"
    )
    assert kept(conn, kitchen) == []

    two = [*one, ev(kitchen, "open", "other.example", hours=ELEVEN_TO_TEN)]
    assert (
        reconcile(conn, {kitchen: two}, candidates=[kitchen], dates=DATES).places[kitchen].state
        == "found"
    )
    assert len(kept(conn, kitchen)) == 7


def test_a_claimed_closure_keeps_found_hours_out(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    items = [
        ev(kitchen, "open", "a.example", hours=ELEVEN_TO_TEN),
        ev(kitchen, "open", "b.example", hours=ELEVEN_TO_TEN),
        ev(kitchen, "permanently_closed", "c.example"),
    ]
    outcome = reconcile(conn, {kitchen: items}, candidates=[kitchen], dates=DATES).places[kitchen]
    assert (outcome.state, outcome.flag) == ("flagged", "may_be_closed")
    assert kept(conn, kitchen) == []


def test_google_places_hours_apply_to_the_trip_only_and_are_never_kept(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    places = [
        ev(kitchen, "open", "maps.google.com", kind="places_api", hours=ELEVEN_TO_TEN),
        ev(kitchen, "open", "places.googleapis.com", kind="places_api", hours=ELEVEN_TO_TEN),
    ]
    result = reconcile(conn, {kitchen: places}, candidates=[kitchen], dates=DATES)
    assert result.places[kitchen].state == "found"
    assert kept(conn, kitchen) == []  # their terms allow brief caching only
    assert [row[:4] for row in exceptions(conn, kitchen)] == [
        (day, False, time(11), time(22)) for day in DATES
    ]

    # Agreeing with a web page, the page's hours are the ones kept.
    mixed = [places[0], ev(kitchen, "open", "guide.example", hours=ELEVEN_TO_TEN)]
    reconcile(conn, {kitchen: mixed}, candidates=[kitchen], dates=DATES)
    assert len(kept(conn, kitchen)) == 7


def test_a_place_with_osm_hours_never_gets_weekly_hours_from_a_lookup(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    before = kept(conn, club)
    own = ev(club, "open", "bluenote.example", kind="own_site", confidence="high",
             hours=ELEVEN_TO_TEN)  # fmt: skip
    assert (
        reconcile(conn, {club: [own]}, candidates=[club], dates=DATES).places[club].state
        == "verified"
    )
    assert kept(conn, club) == before


def test_found_hours_win_over_osm_hours_added_by_a_later_rebuild(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    own = ev(kitchen, "open", "gumbo.example", kind="own_site", confidence="high",
             hours=ELEVEN_TO_TEN)  # fmt: skip
    reconcile(conn, {kitchen: [own]}, candidates=[kitchen], dates=DATES)
    conn.execute(
        "INSERT INTO opening_hours (place_id, weekday, opens, closes)"
        " VALUES (%s, 0, '08:00', '09:00')",
        (kitchen,),
    )
    weekly = PlaceRepository(conn).hours([kitchen])[kitchen].weekly
    assert {(w.span.opens, w.span.closes) for w in weekly} == {(time(11), time(22))}


# --- retrieval -------------------------------------------------------------------------------


def test_a_city_built_on_demand_offers_places_without_hours(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = city["Gumbo Kitchen"]
    conn.execute("DELETE FROM opening_hours WHERE place_id = %s", (kitchen,))
    repo = PlaceRepository(conn, TopicEmbedder())
    food = PlaceQuery(city="lakeside", text="food", categories=("restaurant",))
    assert repo.search(food) == []  # a curated city only offers places with hours
    conn.execute("UPDATE cities SET kind = 'on_demand' WHERE slug = 'lakeside'")
    assert [h.id for h in repo.search(food)] == [kitchen]


# --- the trip --------------------------------------------------------------------------------


@dataclass
class HoursProvider:
    """Finds `found` for the places named in it, "open" (no hours) for the rest; records what it
    was asked to look up and whether hours were needed."""

    found: dict[str, list[Finding]] = field(default_factory=dict)
    name: str = "fake"
    asked: list[tuple[str, bool]] = field(default_factory=list)

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        self.asked.append((place.name, place.needs_hours))
        findings = self.found.get(place.name, [OPEN])
        kind: SourceKind = "own_site" if place.name in self.found else "web"
        return [
            Evidence(place.place_id, f, f"https://{i}.example/", f"{i}.example", kind, self.name)
            for i, f in enumerate(findings)
        ]


def trip(conn: psycopg.Connection[Any], provider: HoursProvider, **stage: Any) -> Any:
    breaker = CircuitBreaker(threshold=3, reset_seconds=60)
    return plan_request(
        REQUEST,
        script(),
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        verification=VerifyStage(
            Verifier(provider, breaker=breaker, cache=EvidenceCache()), **stage
        ),
    )


def test_hours_looked_up_before_solving_are_used_and_kept(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    provider = HoursProvider({"Gumbo Kitchen": [WITH_HOURS]})
    outcome = trip(conn, provider)
    assert ("Gumbo Kitchen", True) in provider.asked
    assert ("Blue Note Cellar", False) in provider.asked  # it has hours: "open" will do
    assert "Gumbo Kitchen" in planned(outcome)
    check = outcome.checks[kitchen]
    assert (check.verified, check.flag) == (True, None)
    assert len(kept(conn, kitchen)) == 7
    looked = conn.execute("SELECT hours_checked_at IS NOT NULL FROM places WHERE id = %s",
                          (kitchen,)).fetchone()  # fmt: skip
    assert looked == (True,)


def test_a_place_nothing_is_found_for_is_planned_at_typical_hours_flagged_and_not_paid_for_twice(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    first = HoursProvider()
    outcome = trip(conn, first)
    assert ("Gumbo Kitchen", True) in first.asked
    assert "Gumbo Kitchen" in planned(outcome)
    assert outcome.checks[kitchen].flag == "hours_unconfirmed"
    stop = next(s for d in outcome.result.days for s in d.stops if s.place_id == kitchen)
    in_window = [(12 * 60, 14 * 60 + 30), (19 * 60, 21 * 60 + 30)]  # typical restaurant hours
    assert any(a <= stop.arrival and stop.departure <= b for a, b in in_window)
    assert kept(conn, kitchen) == []  # typical hours are never stored
    facts = outcome.events  # the event says how many were assumed
    assert any("planned at typical hours" in detail for _, detail in facts)

    again = HoursProvider()
    second = trip(conn, again)
    assert "Gumbo Kitchen" not in [name for name, _ in again.asked]  # looked up lately
    assert second.checks[kitchen].flag == "hours_unconfirmed"


def test_past_the_trips_lookups_a_place_gets_typical_hours_without_a_check_or_a_degradation(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    kitchen = without_hours(conn, city)
    provider = HoursProvider()
    outcome = trip(conn, provider, max_lookups=0)
    assert "Gumbo Kitchen" not in [name for name, _ in provider.asked]
    assert outcome.checks[kitchen].flag == "hours_unconfirmed"
    assert "verification" not in outcome.fallbacks
