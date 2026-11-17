"""ensure_walking_times against real Postgres, with OSRM replaced by a fake: pairs stored once, and
each city's places routed only by the router for its walking graph."""

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from backend.config import get_settings
from backend.pipeline import matrix
from backend.pipeline.matrix import OsrmUnavailable


@pytest.fixture
def routers(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, int]]]:
    """Two invented regions with routers; records (router URL, points) per OSRM call."""
    monkeypatch.setenv("OSRM_URL", "http://osrm-river")
    monkeypatch.setenv("OSRM_GRAPH", "riverland-latest")
    monkeypatch.setenv("OSRM_ROUTERS", '{"hillcountry-latest": "http://osrm-hills"}')
    get_settings.cache_clear()
    calls: list[tuple[str, int]] = []

    def fake_fetch(client: Any, points: list[tuple[float, float]]) -> list[list[float | None]]:
        calls.append((str(client.base_url).rstrip("/"), len(points)))
        return [
            [0.0 if i == j else 60.4 * (i + j) for j in range(len(points))]
            for i in range(len(points))
        ]

    monkeypatch.setattr(matrix, "fetch_durations", fake_fetch)
    yield calls
    monkeypatch.undo()
    get_settings.cache_clear()


def add_city(cur: psycopg.Cursor[Any], slug: str, graph: str | None, n: int) -> list[Any]:
    city = cur.execute(
        "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date, routing_graph)"
        " VALUES (%s, %s, 'XX', 'UTC', 'USD', '2031-01-01', %s) RETURNING id",
        (slug, slug.title(), graph),
    ).fetchone()[0]  # type: ignore[index]
    return [
        cur.execute(
            "INSERT INTO places (city_id, osm_id, name, category, location)"
            " VALUES (%s, %s, 'p', 'attraction', %s) RETURNING id",
            (city, f"node/{slug}{i}", f"SRID=4326;POINT(20.0{i} 10.0)"),
        ).fetchone()[0]  # type: ignore[index]
        for i in range(n)
    ]


def test_stores_every_pair_once_and_skips_cached_sets(
    conn: psycopg.Connection[Any], routers: list[tuple[str, int]]
) -> None:
    with conn.cursor() as cur:
        ids = add_city(cur, "testville", "riverland-latest", 3)

    assert matrix.ensure_walking_times(conn, [str(i) for i in ids]) == 6  # string ids work too
    assert matrix.ensure_walking_times(conn, ids) == 0  # all cached: OSRM not called again
    assert routers == [("http://osrm-river", 3)]
    assert matrix.ensure_walking_times(conn, [ids[0], "00000000-0000-0000-0000-000000000000"]) == 0
    assert routers == [("http://osrm-river", 3)]  # one real place is not a pair
    seconds = conn.execute(
        "SELECT seconds FROM travel_times WHERE origin_id = %s AND dest_id = %s", (ids[0], ids[1])
    ).fetchone()
    assert seconds == (60,)


def test_cities_in_two_regions_each_go_to_their_own_router(
    conn: psycopg.Connection[Any], routers: list[tuple[str, int]]
) -> None:
    # A multi-city trip's pool: two places in each region. No walk is stored between regions.
    with conn.cursor() as cur:
        river = add_city(cur, "testville", "riverland-latest", 2)
        hills = add_city(cur, "lakeside", "hillcountry-latest", 2)

    assert matrix.ensure_walking_times(conn, river + hills) == 4
    assert sorted(routers) == [("http://osrm-hills", 2), ("http://osrm-river", 2)]
    across = conn.execute(
        "SELECT count(*) FROM travel_times WHERE origin_id = ANY(%s) AND dest_id = ANY(%s)",
        (river, hills),
    ).fetchone()
    assert across == (0,)


def test_a_city_with_no_router_is_never_sent_to_another_regions_router(
    conn: psycopg.Connection[Any], routers: list[tuple[str, int]]
) -> None:
    with conn.cursor() as cur:
        served = add_city(cur, "testville", "riverland-latest", 2)
        islands = add_city(cur, "harbourtown", "islands-latest", 2)
        unbuilt = add_city(cur, "newtown", None, 2)  # e.g. built on demand, no graph at all

    with pytest.raises(OsrmUnavailable) as raised:
        matrix.ensure_walking_times(conn, served + islands + unbuilt)
    assert "no walking router for islands-latest (harbourtown)" in str(raised.value)
    assert "newtown" not in str(raised.value)  # no graph by design: estimated, not a failure
    assert routers == [("http://osrm-river", 2)]  # the served city was still routed
    stored = conn.execute(
        "SELECT count(*) FROM travel_times WHERE origin_id = ANY(%s)", (served + islands + unbuilt,)
    ).fetchone()
    assert stored == (2,)
