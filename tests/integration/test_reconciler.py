"""The reconciler against a real database: corroboration before any change, the bounded blast
radius, exceptions rows (never `opening_hours`), and every finding in `verifications`."""

import uuid
from datetime import time
from typing import Any

import psycopg

from backend.llm.extraction import Finding, HourWindow
from backend.retrieval.repository import PlaceRepository
from backend.verification.providers.base import Evidence, SourceKind
from backend.verification.reconciler import reconcile
from tests.integration.test_solver_input import THU, WED

DATES = [WED, THU]


def ev(
    place_id: str,
    status: str,
    domain: str,
    *,
    kind: SourceKind = "web",
    confidence: str = "medium",
    hours: list[HourWindow] | None = None,
) -> Evidence:
    finding = Finding.model_validate(
        {"status": status, "confidence": confidence, "hours": hours, "evidence_quote": "quote"}
    )
    return Evidence(place_id, finding, f"https://{domain}/hours", domain, kind, "web")


def logged(conn: psycopg.Connection[Any], place_id: str) -> list[tuple[str, str, bool]]:
    return conn.execute(
        "SELECT source_domain, finding, applied FROM verifications WHERE place_id = %s"
        " ORDER BY source_domain",
        (place_id,),
    ).fetchall()


def exceptions(conn: psycopg.Connection[Any], place_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT exception_date, is_closed, opens, closes, crosses_midnight, source,"
        " verification_id IS NOT NULL FROM opening_hours_exceptions WHERE place_id = %s"
        " ORDER BY exception_date, opens",
        (place_id,),
    ).fetchall()


def weekly(conn: psycopg.Connection[Any]) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT place_id, weekday, opens, closes FROM opening_hours ORDER BY 1, 2, 3"
    ).fetchall()


def test_a_high_confidence_closure_on_the_venues_own_site_closes_it_on_the_trip_dates(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    before = weekly(conn)
    result = reconcile(
        conn,
        {
            club: [
                ev(
                    club,
                    "permanently_closed",
                    "bluenote.example",
                    kind="own_site",
                    confidence="high",
                )
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    outcome = result.places[club]
    assert (outcome.state, outcome.flag) == ("closed", None)
    assert outcome.sources == ("https://bluenote.example/hours",)
    assert exceptions(conn, club) == [
        (WED, True, None, None, False, "verification", True),
        (THU, True, None, None, False, "verification", True),
    ]
    assert logged(conn, club) == [("bluenote.example", "permanently_closed", True)]
    assert weekly(conn) == before  # opening_hours is never edited
    hours = PlaceRepository(conn).hours([club])[club]
    assert {e.day: e.span for e in hours.exceptions} == {WED: None, THU: None}


def test_one_third_party_closure_is_only_a_flag(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {club: [ev(club, "permanently_closed", "reviews.example", confidence="high")]},
        candidates=[club],
        dates=DATES,
    )
    assert (result.places[club].state, result.places[club].flag) == ("flagged", "may_be_closed")
    assert result.places[club].sources == ("https://reviews.example/hours",)
    assert exceptions(conn, club) == []
    assert logged(conn, club) == [("reviews.example", "permanently_closed", False)]


def test_two_independent_sources_agreeing_close_it(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {
            club: [
                ev(club, "temporarily_closed", "news.example"),
                ev(club, "permanently_closed", "places.googleapis.com", kind="places_api"),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert result.places[club].state == "closed"
    assert len(exceptions(conn, club)) == 2
    assert [applied for _, _, applied in logged(conn, club)] == [True, True]


def test_a_low_confidence_source_does_not_count_towards_corroboration(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {
            club: [
                ev(club, "permanently_closed", "news.example"),
                ev(club, "permanently_closed", "blog.example", confidence="low"),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert result.places[club].state == "flagged"
    assert exceptions(conn, club) == []


def test_a_closure_contested_by_an_independent_open_source_is_only_a_flag(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {
            club: [
                ev(club, "permanently_closed", "news.example"),
                ev(club, "permanently_closed", "blog.example"),
                ev(club, "open", "guide.example"),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert (result.places[club].state, result.places[club].flag) == ("flagged", "may_be_closed")
    assert exceptions(conn, club) == []


def test_the_venues_own_site_saying_open_outweighs_a_third_party_closure(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {
            club: [
                ev(club, "open", "bluenote.example", kind="own_site", confidence="high"),
                ev(club, "permanently_closed", "news.example"),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert (result.places[club].state, result.places[club].flag) == ("verified", None)
    assert result.places[club].sources == ("https://bluenote.example/hours",)
    assert [applied for _, _, applied in logged(conn, club)] == [False, False]


def test_agreeing_new_hours_change_only_the_weekdays_they_list(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    # Wednesday: 18:00 to 02:00, past midnight. Thursday isn't listed, so it stays as it was.
    late = [HourWindow(weekday=WED.weekday(), opens=time(18), closes=time(2))]
    result = reconcile(
        conn,
        {
            club: [
                ev(club, "hours_changed", "guide.example", hours=late),
                ev(club, "hours_changed", "places.googleapis.com", kind="places_api", hours=late),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert result.places[club].state == "changed"
    assert exceptions(conn, club) == [(WED, False, time(18), time(2), True, "verification", True)]
    hours = PlaceRepository(conn).hours([club])[club]
    assert [(e.day, e.span.opens if e.span else None) for e in hours.exceptions] == [
        (WED, time(18))
    ]


def test_new_hours_that_disagree_are_only_a_flag(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    wed = WED.weekday()
    result = reconcile(
        conn,
        {
            club: [
                ev(
                    club,
                    "hours_changed",
                    "a.example",
                    hours=[HourWindow(weekday=wed, opens=time(18), closes=time(2))],
                ),
                ev(
                    club,
                    "hours_changed",
                    "b.example",
                    hours=[HourWindow(weekday=wed, opens=time(17), closes=time(1))],
                ),
            ]
        },
        candidates=[club],
        dates=DATES,
    )
    assert (result.places[club].state, result.places[club].flag) == (
        "flagged",
        "hours_may_have_changed",
    )
    assert exceptions(conn, club) == []


def test_only_low_confidence_open_confirms_nothing(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club = city["Blue Note Cellar"]
    result = reconcile(
        conn,
        {club: [ev(club, "open", "a.example", confidence="low")]},
        candidates=[club],
        dates=DATES,
    )
    assert result.places[club].state == "unconfirmed"
    assert logged(conn, club) == [("a.example", "open", False)]


def test_evidence_outside_the_candidate_set_or_the_database_is_rejected_unlogged(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    club, kitchen = city["Blue Note Cellar"], city["Gumbo Kitchen"]
    stranger = str(uuid.uuid4())
    strong = {"kind": "own_site", "confidence": "high"}
    result = reconcile(
        conn,
        {
            kitchen: [ev(kitchen, "permanently_closed", "k.example", **strong)],  # type: ignore[arg-type]
            stranger: [ev(stranger, "permanently_closed", "s.example", **strong)],  # type: ignore[arg-type]
            "not-a-uuid": [ev("not-a-uuid", "permanently_closed", "n.example", **strong)],  # type: ignore[arg-type]
            # Filed under the club, but about another place.
            club: [ev(kitchen, "permanently_closed", "k.example", **strong)],  # type: ignore[arg-type]
        },
        candidates=[club, stranger, "not-a-uuid"],
        dates=DATES,
    )
    assert result.rejected == 4
    assert result.places == {}
    assert conn.execute("SELECT count(*) FROM verifications").fetchone() == (0,)
    assert exceptions(conn, kitchen) == [] and exceptions(conn, club) == []


def test_newer_evidence_replaces_earlier_verification_rows_but_never_manual_or_osm_ones(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    museum = city["Old Harbour Museum"]  # the fixture closes it on THU with a manual exception
    conn.execute(
        "INSERT INTO opening_hours_exceptions (place_id, exception_date, opens, closes, source)"
        " VALUES (%s, %s, '10:00', '12:00', 'osm')",
        (museum, WED),
    )
    closed = ev(museum, "temporarily_closed", "museum.example", kind="own_site", confidence="high")
    reconcile(conn, {museum: [closed]}, candidates=[museum], dates=DATES)
    # The verified closure outranks OSM's Wednesday hours; the manual Thursday row outranks both.
    hours = PlaceRepository(conn).hours([museum])[museum]
    assert sorted((e.day, e.span) for e in hours.exceptions) == [(WED, None), (THU, None)]
    assert len(exceptions(conn, museum)) == 4  # osm WED, verification WED and THU, manual THU

    reopened = ev(museum, "open", "museum.example", kind="own_site", confidence="high")
    result = reconcile(conn, {museum: [reopened]}, candidates=[museum], dates=DATES)
    assert result.places[museum].state == "verified"
    assert [row[5] for row in exceptions(conn, museum)] == ["osm", "manual"]
