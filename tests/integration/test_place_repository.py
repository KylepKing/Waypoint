"""PlaceRepository against real Postgres + pgvector + PostGIS, on an invented city.

Embeddings are fake but exact: each place's vector points along the "topic" axes it is about, and
the fake embedder maps query words onto the same axes, so the expected ranking is known.
"""

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from backend.retrieval.queries import Area, PlaceQuery
from backend.retrieval.repository import PlaceRepository, UnknownCity

DIM = 768
TOPICS = {"jazz": 0, "food": 1, "garden": 2, "history": 3, "quiet": 4}
CENTRE = (10.0, 20.0)  # lat, lon: a made-up spot; only distances matter


def vector(**weights: float) -> list[float]:
    v = [0.0] * DIM
    for topic, w in weights.items():
        v[TOPICS[topic]] = w
    norm = sum(x * x for x in v) ** 0.5 or 1.0
    return [x / norm for x in v]


class TopicEmbedder:
    model = "fake-topics"

    def embed(self, text: str) -> list[float]:
        words = text.lower().split()
        return vector(**{t: 1.0 for t in TOPICS if any(t in w for w in words)})


def literal(v: list[float]) -> str:
    return "[" + ",".join(str(x) for x in v) + "]"


def add_place(
    cur: psycopg.Cursor[Any],
    city: object,
    name: str,
    category: str,
    north_m: float,
    embedding: list[float] | None,
    hours: bool = True,
    aspects: dict[str, float] | None = None,
) -> str:
    lat = CENTRE[0] + north_m / 111_000
    row = cur.execute(
        "INSERT INTO places (city_id, osm_id, name, category, location, embedding)"
        " VALUES (%s, %s, %s, %s, %s, %s::vector) RETURNING id::text",
        (
            city,
            f"node/{name}",
            name,
            category,
            f"SRID=4326;POINT({CENTRE[1]} {lat})",
            None if embedding is None else literal(embedding),
        ),
    ).fetchone()
    assert row is not None
    if hours:
        cur.execute(
            "INSERT INTO opening_hours (place_id, weekday, opens, closes)"
            " VALUES (%s, 0, '09:00', '17:00')",
            (row[0],),
        )
    for aspect, score in (aspects or {}).items():
        cur.execute(
            "INSERT INTO place_aspects (place_id, aspect, score, source)"
            " VALUES (%s, %s, %s, 'computed')",
            (row[0], aspect, score),
        )
    return str(row[0])


@pytest.fixture
def repo(conn: psycopg.Connection[Any]) -> Iterator[PlaceRepository]:
    with conn.cursor() as cur:
        city = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
            " VALUES ('riverton', 'Riverton', 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        other = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
            " VALUES ('elsewhere', 'Elsewhere', 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        add_place(
            cur, city, "Blue Note Cellar", "venue", 100, vector(jazz=1), aspects={"noise": -0.8}
        )
        add_place(cur, city, "Jazz & Gumbo House", "restaurant", 300, vector(jazz=0.6, food=0.8))
        add_place(
            cur,
            city,
            "Quiet Courtyard Inn",
            "hotel",
            200,
            vector(quiet=1),
            hours=False,
            aspects={"noise": 0.9},
        )
        add_place(
            cur,
            city,
            "Busy Strip Hotel",
            "hotel",
            50,
            vector(jazz=0.3, food=0.95),
            hours=False,
            aspects={"noise": -0.5},
        )
        add_place(cur, city, "Moonlight Garden", "attraction", 3000, vector(garden=1, quiet=0.5))
        add_place(cur, city, "No Hours Jazz Club", "venue", 80, vector(jazz=1), hours=False)
        add_place(cur, city, "Unembedded Museum", "attraction", 120, None)
        add_place(cur, other, "Faraway Jazz Bar", "venue", 0, vector(jazz=1))
    yield PlaceRepository(conn, TopicEmbedder())


def names(hits: list[Any]) -> list[str]:
    return [h.name for h in hits]


def test_text_search_ranks_by_meaning_within_the_city(repo: PlaceRepository) -> None:
    hits = repo.search(PlaceQuery(city="riverton", text="live jazz", limit=3))
    assert names(hits) == ["Blue Note Cellar", "Jazz & Gumbo House", "Busy Strip Hotel"]
    assert hits[0].similarity == pytest.approx(1.0)
    assert hits[0].reasons == ("matched: live jazz",)
    assert "Faraway Jazz Bar" not in names(repo.search(PlaceQuery(city="riverton", text="jazz")))


def test_places_without_hours_are_left_out_but_hotels_are_exempt(repo: PlaceRepository) -> None:
    found = names(repo.search(PlaceQuery(city="riverton", text="jazz", limit=10)))
    assert "No Hours Jazz Club" not in found
    assert "Busy Strip Hotel" in found
    relaxed = names(
        repo.search(PlaceQuery(city="riverton", text="jazz", limit=10, require_hours=False))
    )
    assert "No Hours Jazz Club" in relaxed


def test_category_and_aspect_filters(repo: PlaceRepository) -> None:
    quiet_hotels = repo.search(
        PlaceQuery(
            city="riverton", text="hotel", categories=("hotel",), min_aspects=(("noise", 0.5),)
        )
    )
    assert names(quiet_hotels) == ["Quiet Courtyard Inn"]
    assert quiet_hotels[0].aspects == {"noise": pytest.approx(0.9)}
    assert "noise +0.90 (wanted >= +0.50)" in quiet_hotels[0].reasons


def test_area_limits_and_reports_distance(repo: PlaceRepository) -> None:
    area = Area(CENTRE[0], CENTRE[1], 1000)
    hits = repo.search(PlaceQuery(city="riverton", text="garden", area=area, limit=10))
    assert "Moonlight Garden" not in names(hits)  # 3 km away
    assert all(h.distance_m is not None and h.distance_m <= 1000 for h in hits)


def test_spatial_search_without_text_is_nearest_first(repo: PlaceRepository) -> None:
    hits = repo.search(PlaceQuery(city="riverton", area=Area(CENTRE[0], CENTRE[1], 500), limit=3))
    assert names(hits) == ["Busy Strip Hotel", "Blue Note Cellar", "Unembedded Museum"]
    assert all(h.similarity is None for h in hits)
    assert hits[0].distance_m == pytest.approx(50, abs=2)


def test_exclude_ids(repo: PlaceRepository) -> None:
    first = repo.search(PlaceQuery(city="riverton", text="jazz", limit=1))[0]
    again = repo.search(PlaceQuery(city="riverton", text="jazz", limit=1, exclude_ids=(first.id,)))
    assert again[0].id != first.id


def test_filtered_vector_search_still_fills_the_limit(conn: psycopg.Connection[Any]) -> None:
    # Many near-identical jazz venues, few matching the filter: an approximate index scan without
    # iterative scanning can stop short of the limit.
    with conn.cursor() as cur:
        city = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
            " VALUES ('crowded', 'Crowded', 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        for i in range(300):
            add_place(cur, city, f"Jazz Venue {i}", "venue", i, vector(jazz=1, food=i / 1000))
        for i in range(5):
            add_place(cur, city, f"Jazz Restaurant {i}", "restaurant", i, vector(jazz=0.2, food=1))
    repo = PlaceRepository(conn, TopicEmbedder())
    hits = repo.search(PlaceQuery(city="crowded", text="jazz", categories=("restaurant",), limit=5))
    assert len(hits) == 5


def test_unknown_city(repo: PlaceRepository) -> None:
    with pytest.raises(UnknownCity):
        repo.search(PlaceQuery(city="atlantis", text="jazz"))


def test_text_query_needs_an_embedder(conn: psycopg.Connection[Any], repo: PlaceRepository) -> None:
    with pytest.raises(ValueError, match="embedder"):
        PlaceRepository(conn).search(PlaceQuery(city="riverton", text="jazz"))
