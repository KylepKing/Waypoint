"""Retrieval to solver, end to end on an invented city: search, build the solver input from the
database (hours, exceptions, travel times), plan the trip, and check the plan from scratch."""

import math
from collections.abc import Sequence
from datetime import date, time
from typing import Any

import psycopg
import pytest

from backend.retrieval.candidates import TripRequestParts, build
from backend.retrieval.queries import PlaceQuery, merge
from backend.retrieval.repository import PlaceRepository
from backend.solvers import chain
from backend.solvers.chain import ChainOptions
from backend.solvers.itinerary import SolveOptions
from tests.integration.test_place_repository import TopicEmbedder, add_place, vector
from tests.solvers.fixtures import assert_valid

WED, THU = date(2031, 6, 4), date(2031, 6, 5)  # a Wednesday and a Thursday
FAST = ChainOptions(routing=SolveOptions(time_limit_seconds=2, search="greedy"), tier2=False)


@pytest.fixture
def city(conn: psycopg.Connection[Any]) -> dict[str, str]:
    return make_lakeside(conn)


def make_lakeside(conn: psycopg.Connection[Any]) -> dict[str, str]:
    """Places in "Lakeside": a jazz club, a museum closed on Thursday by a dated exception, a
    restaurant, and two hotels. Returns name -> id."""
    with conn.cursor() as cur:
        city_id = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
            " VALUES ('lakeside', 'Lakeside', 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        ids = {
            "Blue Note Cellar": add_place(
                cur, city_id, "Blue Note Cellar", "venue", 300, vector(jazz=1)
            ),
            "Old Harbour Museum": add_place(
                cur, city_id, "Old Harbour Museum", "attraction", 500, vector(history=1)
            ),
            "Gumbo Kitchen": add_place(
                cur, city_id, "Gumbo Kitchen", "restaurant", 200, vector(food=1)
            ),
            "Lakeside Inn": add_place(
                cur, city_id, "Lakeside Inn", "hotel", 0, vector(quiet=1), hours=False
            ),
            "Far Hotel": add_place(
                cur, city_id, "Far Hotel", "hotel", 4000, vector(quiet=1), hours=False
            ),
        }
        # add_place gives every place Monday 09:00-17:00; widen to every day, evenings included.
        cur.execute("DELETE FROM opening_hours")
        for name in ("Blue Note Cellar", "Old Harbour Museum", "Gumbo Kitchen"):
            for weekday in range(7):
                cur.execute(
                    "INSERT INTO opening_hours (place_id, weekday, opens, closes)"
                    " VALUES (%s, %s, '09:00', '23:00')",
                    (ids[name], weekday),
                )
        cur.execute(
            "INSERT INTO opening_hours_exceptions (place_id, exception_date, is_closed, source)"
            " VALUES (%s, %s, true, 'manual')",
            (ids["Old Harbour Museum"], THU),
        )
    return ids


def straight_line_times(conn: psycopg.Connection[Any]) -> Any:
    """Stands in for the OSRM matrix builder: 80 m a minute, as the crow flies."""
    calls: list[list[str]] = []

    def ensure(ids: Sequence[str]) -> None:
        calls.append(list(ids))
        rows = conn.execute(
            "SELECT id::text, ST_Y(location::geometry), ST_X(location::geometry) FROM places"
            " WHERE id = ANY(%s::uuid[])",
            (list(ids),),
        ).fetchall()
        for a, alat, alon in rows:
            for b, blat, blon in rows:
                if a != b:
                    metres = math.hypot((alat - blat) * 111_000, (alon - blon) * 111_000)
                    conn.execute(
                        "INSERT INTO travel_times (origin_id, dest_id, mode, seconds)"
                        " VALUES (%s, %s, 'walk', %s) ON CONFLICT DO NOTHING",
                        (a, b, round(metres / 80 * 60)),
                    )

    ensure.calls = calls  # type: ignore[attr-defined]
    return ensure


def test_search_to_solver_to_a_valid_plan(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    repo = PlaceRepository(conn, TopicEmbedder())
    stops = merge(
        repo.search(PlaceQuery(city="lakeside", text="jazz", categories=("venue",))),
        repo.search(PlaceQuery(city="lakeside", text="history", categories=("attraction",))),
        repo.search(PlaceQuery(city="lakeside", text="food", categories=("restaurant",))),
    )
    hotels = repo.search(PlaceQuery(city="lakeside", text="quiet", categories=("hotel",)))
    request = TripRequestParts(
        dates=(WED, THU),
        day_start=time(9),
        day_end=time(22),
        must_include=frozenset({city["Blue Note Cellar"]}),
    )
    ensure = straight_line_times(conn)
    solver_input = build(repo, request, stops, hotels, ensure)

    # one call to fill travel times, for stops and hotels together
    assert len(ensure.calls) == 1 and set(ensure.calls[0]) == set(city.values())

    by_name = {c.name: c for c in solver_input.candidates}
    assert set(by_name) == {"Blue Note Cellar", "Old Harbour Museum", "Gumbo Kitchen"}
    assert by_name["Old Harbour Museum"].windows[THU] == ()  # the dated exception closes it
    assert by_name["Old Harbour Museum"].windows[WED] != ()
    assert by_name["Gumbo Kitchen"].meal and not by_name["Blue Note Cellar"].meal
    assert by_name["Blue Note Cellar"].must_include
    assert solver_input.reasons[city["Blue Note Cellar"]] == ("matched: jazz",)

    result = chain.plan_trip(
        solver_input.trip, solver_input.hotels, solver_input.candidates, solver_input.matrix, FAST
    )
    assert result.status in ("optimal", "feasible")
    assert_valid(result, solver_input.trip, solver_input.candidates, solver_input.matrix)
    visited = {s.place_id for d in result.days for s in d.stops}
    assert city["Blue Note Cellar"] in visited
    museum_days = [
        d.date for d in result.days for s in d.stops if s.place_id == city["Old Harbour Museum"]
    ]
    assert museum_days in ([], [WED])  # never on Thursday, when it's closed


def test_hits_without_hours_get_no_windows(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    repo = PlaceRepository(conn, TopicEmbedder())
    unscheduled = repo.search(
        PlaceQuery(city="lakeside", text="quiet", categories=("hotel",), require_hours=False)
    )
    solver_input = build(repo, TripRequestParts(dates=(WED,)), unscheduled, [], lambda ids: None)
    assert solver_input.candidates == []  # hotels are never stops
