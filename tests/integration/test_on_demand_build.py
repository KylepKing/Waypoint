"""Building a city on demand into a real database, from fake Overpass data: the city row (kind,
OSM id, currency, timezone, no routing graph), places through the curated rules, hours, aspects,
descriptions and embeddings, and a rebuild that adds nothing twice."""

from datetime import date
from typing import Any

import psycopg
import pytest

from backend.config import get_settings
from backend.pipeline.on_demand import BuildFailed, Located, build_city
from tests.test_on_demand import ELEMENTS, overpass

LISBON = Located(
    name="Lisbon",
    display_name="Lisbon, Portugal",
    country="PT",
    lat=38.7077507,
    lon=-9.1365919,
    bbox=(-9.2298356, 38.6913994, -9.0863328, 38.7967584),
    osm_ref="relation/5400890",
)
HOURS = {**ELEMENTS[0], "tags": {**ELEMENTS[0]["tags"], "opening_hours": "Tu-Su 10:00-18:00"}}
ADULT = {
    "type": "node",
    "id": 5,
    "lat": 38.7,
    "lon": -9.13,
    "tags": {"name": "Pink Club", "amenity": "stripclub"},
}
LINES = [
    {
        "type": "way",
        "id": 9,
        "tags": {"highway": "primary"},
        "geometry": [{"lat": 38.7, "lon": -9.14}, {"lat": 38.71, "lon": -9.13}],
    }
]


def encode(texts: list[str]) -> list[list[float]]:
    dim = get_settings().embedding_dim
    return [[1.0] + [0.0] * (dim - 1) for _ in texts]


def build(conn: psycopg.Connection[Any], elements: list[dict[str, Any]]) -> dict[str, int]:
    return build_city(
        conn,
        LISBON,
        snapshot=date(2031, 6, 1),
        client=overpass(elements, LINES),
        encode=encode,
        model_name="test-model",
        timezone_at=lambda lat, lon: "Europe/Lisbon",
    )


def test_a_city_is_built_from_live_osm_through_the_curated_rules(
    conn: psycopg.Connection[Any],
) -> None:
    counts = build(conn, [HOURS, *ELEMENTS[1:], ADULT])
    assert counts["places"] == 2 and counts["with_hours"] == 1 and counts["embedded"] == 2

    city = conn.execute(
        "SELECT slug, name, country, timezone, currency, kind, osm_ref, routing_graph,"
        " snapshot_date, ST_XMin(bbox::geometry) < -9.2 FROM cities"
    ).fetchone()
    assert city == (
        "lisbon-pt",
        "Lisbon",
        "PT",
        "Europe/Lisbon",
        "EUR",
        "on_demand",
        "relation/5400890",
        None,  # no routing graph: walking times are estimated
        date(2031, 6, 1),
        True,
    )
    places = conn.execute(
        "SELECT name, category, description_source, embedding_model,"
        " description LIKE '%%in Lisbon.' FROM places ORDER BY name"
    ).fetchall()
    assert places == [
        ("Cervejaria", "restaurant", "osm", "test-model", True),
        ("Museu do Fado", "attraction", "osm", "test-model", True),
    ]  # the strip club and the unnamed bar aren't places
    hours = conn.execute(
        "SELECT count(DISTINCT weekday) FROM opening_hours h JOIN places p ON p.id = h.place_id"
        " WHERE p.name = 'Museu do Fado'"
    ).fetchone()
    assert hours == (6,)  # Tuesday to Sunday
    roads = conn.execute("SELECT count(*) FROM osm_features WHERE kind = 'road_major'").fetchone()
    assert roads == (1,)
    scored = conn.execute("SELECT count(*) FROM place_aspects").fetchone()
    assert scored is not None and scored[0] > 0


def test_building_again_updates_rather_than_duplicates(conn: psycopg.Connection[Any]) -> None:
    build(conn, ELEMENTS)
    again = build(conn, ELEMENTS)
    assert again["embedded"] == 0  # already embedded with this model
    assert conn.execute("SELECT count(*) FROM cities").fetchone() == (1,)
    assert conn.execute("SELECT count(*) FROM places").fetchone() == (2,)


def test_a_city_with_nothing_to_plan_with_saves_nothing(conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(BuildFailed):
        build(conn, [ELEMENTS[2]])  # only an unnamed bar
    assert conn.execute("SELECT count(*) FROM cities").fetchone() == (0,)
