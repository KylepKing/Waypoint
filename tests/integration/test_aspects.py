"""aspects.py's SQL against real PostGIS, on a hand-built two-place city."""

from typing import Any

import psycopg

from backend.pipeline import aspects

# Two places about 1.1km apart in New Orleans.
BUSY = (-90.0650, 29.9580)
QUIET = (-90.0650, 29.9480)


def point(lon: float, lat: float) -> str:
    return f"SRID=4326;POINT({lon} {lat})"


def offset(lonlat: tuple[float, float], east_m: float) -> str:
    lon, lat = lonlat
    return point(lon + east_m / 96_500, lat)  # ~96.5km per degree of longitude here


def make_city(cur: psycopg.Cursor[Any]) -> object:
    row = cur.execute(
        "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
        " VALUES ('test', 'Test', 'US', 'America/Chicago', 'USD', '2026-10-13') RETURNING id"
    ).fetchone()
    assert row is not None
    return row[0]


def add_place(
    cur: psycopg.Cursor[Any],
    city_id: object,
    osm_id: str,
    where: str,
    category: str = "attraction",
    price_minor: int | None = None,
) -> object:
    row = cur.execute(
        "INSERT INTO places (city_id, osm_id, name, category, location, price_minor)"
        " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (city_id, osm_id, osm_id, category, where, price_minor),
    ).fetchone()
    assert row is not None
    return row[0]


def add_feature(
    cur: psycopg.Cursor[Any], city_id: object, osm_id: str, kind: str, geom: str
) -> None:
    cur.execute(
        "INSERT INTO osm_features (city_id, osm_id, kind, geom) VALUES (%s, %s, %s, %s)",
        (city_id, osm_id, kind, geom),
    )


def scores(cur: psycopg.Cursor[Any], aspect: str) -> dict[object, tuple[float, int | None]]:
    rows = cur.execute(
        "SELECT place_id, score, sample_size FROM place_aspects WHERE aspect = %s", (aspect,)
    ).fetchall()
    return {place_id: (score, sample) for place_id, score, sample in rows}


def test_busy_street_scores_walkable_and_loud(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        city = make_city(cur)
        busy = add_place(cur, city, "node/1", point(*BUSY))
        quiet = add_place(cur, city, "node/2", point(*QUIET))
        for i in range(5):  # shops within 400m of the busy place only
            add_feature(cur, city, f"node/1{i}", "poi", offset(BUSY, 50 + i * 40))
        add_feature(
            cur,
            city,
            "way/1",
            "footway",
            f"SRID=4326;LINESTRING({BUSY[0] - 0.002} {BUSY[1]}, {BUSY[0] + 0.002} {BUSY[1]})",
        )
        add_feature(cur, city, "node/20", "bar", offset(BUSY, 80))
        add_feature(
            cur,
            city,
            "way/2",
            "road_major",
            f"SRID=4326;LINESTRING({BUSY[0]} {BUSY[1] + 0.0002},"
            f" {BUSY[0] + 0.01} {BUSY[1] + 0.0002})",
        )

        counts = aspects.compute(conn, city)

        walk, noise = scores(cur, "walkability"), scores(cur, "noise")
    assert counts == {"walkability": 2, "noise": 2, "value": 0}
    assert walk[busy] == (1.0, 5) and walk[quiet] == (-1.0, 0)
    # positive noise means quiet
    assert noise[busy] == (-1.0, 1) and noise[quiet] == (1.0, 0)


def test_a_bar_does_not_count_itself(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        city = make_city(cur)
        bar = add_place(cur, city, "node/1", point(*BUSY), category="venue")
        add_feature(cur, city, "node/1", "bar", point(*BUSY))
        add_feature(cur, city, "node/1", "poi", point(*BUSY))

        aspects.compute(conn, city)

        assert scores(cur, "noise")[bar][1] == 0
        assert scores(cur, "walkability")[bar][1] == 0


def test_value_ranks_price_within_category_and_needs_peers(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        city = make_city(cur)
        restaurants = [
            add_place(
                cur, city, f"node/{i}", point(*BUSY), "restaurant", price_minor=1000 * (i + 1)
            )
            for i in range(5)
        ]
        lone_hotel = add_place(cur, city, "node/9", point(*QUIET), "hotel", price_minor=20000)

        aspects.compute(conn, city)

        value = scores(cur, "value")
    assert value[restaurants[0]][0] == 1.0  # cheapest
    assert value[restaurants[-1]][0] == -1.0  # dearest
    assert lone_hotel not in value  # fewer than 5 priced peers


def test_recomputing_replaces_rather_than_duplicates(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        city = make_city(cur)
        add_place(cur, city, "node/1", point(*BUSY))
        aspects.compute(conn, city)
        aspects.compute(conn, city)
        count = cur.execute("SELECT count(*) FROM place_aspects").fetchone()
    assert count == (2,)
