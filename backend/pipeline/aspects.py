"""Compute place_aspects for a city from geometry and price (decision 4). Pure SQL over PostGIS.

    python -m backend.pipeline.aspects new-orleans

Every score is a percentile within the city, mapped to -1..1, where positive is better:

    walkability  POI density within 400m, plus footway/pedestrian length within 300m
    noise        distance to the nearest major road, plus bars within 150m; positive means quiet
    value        price percentile within (city, category); cheaper is better. Only for places
                 with a price, in categories with at least 5 priced places.

Deterministic: the same extract always produces the same scores, so an eval regression can't come
from a re-scoring.
"""

import argparse
import logging
from typing import Any

import psycopg

from backend.db.session import sync_database_url

logger = logging.getLogger(__name__)

WALK_POI_RADIUS_M = 400
WALK_FOOTWAY_RADIUS_M = 300
NOISE_BAR_RADIUS_M = 150
NOISE_NO_ROAD_M = 5000  # used when a city has no major road at all
VALUE_MIN_PEERS = 5

# Each query yields (place_id, score, sample_size). A place's own feature rows share its osm_id
# and are excluded, so a bar doesn't count itself as a nearby bar.
WALKABILITY = """
WITH raw AS (
  SELECT p.id,
    (SELECT count(*) FROM osm_features f
      WHERE f.city_id = p.city_id AND f.kind = 'poi'
        AND f.osm_id IS DISTINCT FROM p.osm_id
        AND ST_DWithin(f.geom, p.location, %(poi_radius)s)) AS pois,
    (SELECT coalesce(sum(ST_Length(
              ST_Intersection(f.geom, ST_Buffer(p.location, %(foot_radius)s)))), 0)
       FROM osm_features f
      WHERE f.city_id = p.city_id AND f.kind = 'footway'
        AND ST_DWithin(f.geom, p.location, %(foot_radius)s)) AS footway_m
  FROM places p WHERE p.city_id = %(city_id)s
)
SELECT id,
  percent_rank() OVER (ORDER BY pois) + percent_rank() OVER (ORDER BY footway_m) - 1,
  pois
FROM raw
"""

# A city without roads (a dense one built on demand) is checked for once: the nearest-road search
# would otherwise walk every city's features for each of its places, and find none.
NOISE = """
WITH roads AS MATERIALIZED (
  SELECT EXISTS (SELECT 1 FROM osm_features
                  WHERE city_id = %(city_id)s AND kind = 'road_major') AS any_road
), raw AS (
  SELECT p.id,
    CASE WHEN (SELECT any_road FROM roads) THEN
      (SELECT ST_Distance(f.geom, p.location) FROM osm_features f
        WHERE f.city_id = p.city_id AND f.kind = 'road_major'
        ORDER BY f.geom <-> p.location LIMIT 1)
    ELSE %(no_road)s END AS road_m,
    (SELECT count(*) FROM osm_features f
      WHERE f.city_id = p.city_id AND f.kind = 'bar'
        AND f.osm_id IS DISTINCT FROM p.osm_id
        AND ST_DWithin(f.geom, p.location, %(bar_radius)s)) AS bars
  FROM places p WHERE p.city_id = %(city_id)s
)
SELECT id,
  1 - percent_rank() OVER (ORDER BY road_m DESC) - percent_rank() OVER (ORDER BY bars),
  bars
FROM raw
"""

VALUE = """
WITH priced AS (
  SELECT id, category, price_minor, count(*) OVER (PARTITION BY category) AS peers
  FROM places WHERE city_id = %(city_id)s AND price_minor IS NOT NULL
)
SELECT id,
  1 - 2 * percent_rank() OVER (PARTITION BY category ORDER BY price_minor),
  peers
FROM priced WHERE peers >= %(min_peers)s
"""

ASPECTS = {"walkability": WALKABILITY, "noise": NOISE, "value": VALUE}


def compute(conn: psycopg.Connection[Any], city_id: object) -> dict[str, int]:
    """Replace the city's computed aspects. Returns the number of places scored per aspect."""
    params = {
        "city_id": city_id,
        "poi_radius": WALK_POI_RADIUS_M,
        "foot_radius": WALK_FOOTWAY_RADIUS_M,
        "bar_radius": NOISE_BAR_RADIUS_M,
        "no_road": NOISE_NO_ROAD_M,
        "min_peers": VALUE_MIN_PEERS,
    }
    counts = {}
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM place_aspects WHERE source = 'computed'"
            " AND place_id IN (SELECT id FROM places WHERE city_id = %s)",
            (city_id,),
        )
        for aspect, query in ASPECTS.items():
            cur.execute(
                f"""
                INSERT INTO place_aspects (place_id, aspect, score, source, sample_size)
                SELECT id, %(aspect)s, greatest(-1, least(1, score)), 'computed', sample_size
                FROM ({query}) AS scored (id, score, sample_size)
                """,
                {**params, "aspect": aspect},
            )
            counts[aspect] = cur.rowcount
    return counts


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("city", help="a city slug (backend/pipeline/cities.py)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    with psycopg.connect(sync_database_url()) as conn:
        row = conn.execute("SELECT id FROM cities WHERE slug = %s", (args.city,)).fetchone()
        if row is None:
            raise SystemExit(f"{args.city} is not loaded; run ingest_osm first")
        counts = compute(conn, row[0])
    logger.info("places scored: %s", counts)


if __name__ == "__main__":
    main()
