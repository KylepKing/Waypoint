"""Load one city from a Geofabrik extract: places, their opening hours, and aspect features.

    python -m backend.pipeline.ingest_osm new-orleans --snapshot-date 2026-10-13

Two passes over the extract. The first finds the city's administrative boundary; the second keeps
everything inside it. Re-running is safe: places are upserted by OSM id, and hours and features for
the city are replaced.
"""

import argparse
import json
import logging
import time as clock
from collections import Counter
from collections.abc import Container, Iterator
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import holidays
import osmium
import psycopg
import shapely
from shapely import wkb
from shapely.geometry.base import BaseGeometry
from shapely.prepared import PreparedGeometry, prep

from backend.db.session import sync_database_url
from backend.money import currency_for_country
from backend.pipeline import parse_hours
from backend.pipeline.cities import CityDefinition, city_definition
from backend.pipeline.osm_tags import (
    VISIT_MINUTES,
    line_feature_kind,
    place_category,
    point_feature_kinds,
)

logger = logging.getLogger(__name__)

RAW_DATA = Path(__file__).resolve().parents[2] / "data" / "raw"
HOURS_HORIZON_DAYS = 365  # opening_hours rows are materialized for snapshot_date .. +1 year
_wkb = osmium.geom.WKBFactory()


@dataclass
class Place:
    osm_id: str
    name: str
    category: str
    point: BaseGeometry
    tags: dict[str, str]


@dataclass
class Extract:
    places: list[Place] = field(default_factory=list)
    features: list[tuple[str, str, bytes]] = field(default_factory=list)  # osm_id, kind, WKB


# --- reading the extract -------------------------------------------------------------------------


def find_boundary(pbf: Path, city: CityDefinition) -> BaseGeometry:
    areas = osmium.FileProcessor(str(pbf)).with_areas(
        osmium.filter.TagFilter(("boundary", "administrative"))
    )
    for obj in areas:
        if not isinstance(obj, osmium.osm.Area):
            continue
        if city.boundary_osm_id is not None:
            matches = not obj.from_way() and obj.orig_id() == city.boundary_osm_id
        else:
            matches = (
                obj.tags.get("name") == city.boundary_name
                and obj.tags.get("admin_level") == city.boundary_admin_level
            )
        if matches:
            return wkb.loads(_wkb.create_multipolygon(obj), hex=True)
    which = (
        f"relation {city.boundary_osm_id}"
        if city.boundary_osm_id is not None
        else f"{city.boundary_name!r} (admin level {city.boundary_admin_level})"
    )
    raise SystemExit(f"boundary {which} not found in {pbf.name}")


def read_extract(pbf: Path, boundary: BaseGeometry) -> Extract:
    inside = prep(boundary)
    extract = Extract()
    processor = (
        osmium.FileProcessor(str(pbf))
        .with_areas(osmium.filter.KeyFilter("tourism", "amenity", "leisure", "historic", "landuse"))
        .with_filter(osmium.filter.EmptyTagFilter())
    )
    for obj in processor:
        if isinstance(obj, osmium.osm.Node):
            _add_point(extract, inside, f"node/{obj.id}", dict(obj.tags), _node_point(obj))
        elif isinstance(obj, osmium.osm.Way):
            _add_line(extract, inside, obj)
        elif isinstance(obj, osmium.osm.Area):
            # Every closed way is also an area; skip the geometry work for ones we'd discard.
            if not (place_category(obj.tags) or point_feature_kinds(obj.tags)):
                continue
            kind = "way" if obj.from_way() else "relation"
            point = _area_centroid(obj)
            if point is not None:
                _add_point(extract, inside, f"{kind}/{obj.orig_id()}", dict(obj.tags), point)
    return extract


def _node_point(node: osmium.osm.Node) -> BaseGeometry | None:
    if not node.location.valid():
        return None
    return shapely.Point(node.location.lon, node.location.lat)


def _area_centroid(area: osmium.osm.Area) -> BaseGeometry | None:
    try:
        geom = wkb.loads(_wkb.create_multipolygon(area), hex=True)
    except (RuntimeError, osmium.InvalidLocationError):
        return None  # broken multipolygon or a way cut off at the extract's edge
    # A point guaranteed inside the shape; a centroid can fall outside an L-shaped building.
    return geom.point_on_surface()


def _add_point(
    extract: Extract,
    inside: "PreparedGeometry[Any]",
    osm_id: str,
    tags: dict[str, str],
    point: BaseGeometry | None,
) -> None:
    category = place_category(tags)
    kinds = point_feature_kinds(tags)
    if point is None or not (category or kinds) or not inside.contains(point):
        return
    if category:
        extract.places.append(Place(osm_id, tags["name"], category, point, tags))
    extract.features.extend((osm_id, kind, point.wkb) for kind in kinds)


def _add_line(extract: Extract, inside: "PreparedGeometry[Any]", way: osmium.osm.Way) -> None:
    kind = line_feature_kind(way.tags)
    if kind is None:
        return
    try:
        line = wkb.loads(_wkb.create_linestring(way), hex=True)
    except (RuntimeError, osmium.InvalidLocationError):
        return
    if inside.intersects(line):
        extract.features.append((f"way/{way.id}", kind, line.wkb))


# --- opening hours -------------------------------------------------------------------------------


@dataclass
class HoursRows:
    weekly: list[tuple[str, parse_hours.WeeklyRow]] = field(default_factory=list)
    exceptions: list[tuple[str, parse_hours.ExceptionRow]] = field(default_factory=list)
    outcome: Counter[str] = field(default_factory=Counter)
    rejected: Counter[str] = field(default_factory=Counter)


def build_hours(places: list[Place], city: CityDefinition, snapshot: date) -> HoursRows:
    end = snapshot + timedelta(days=HOURS_HORIZON_DAYS)
    try:
        public_holidays: Container[date] = holidays.country_holidays(
            city.country,
            subdiv=city.holiday_subdivision,
            years=range(snapshot.year, end.year + 1),
            observed=False,
        )
    except NotImplementedError:  # a country the holidays package doesn't cover: `PH` never matches
        logger.warning("no public holidays known for %s", city.country)
        public_holidays = frozenset()
    rows = HoursRows()
    for place in places:
        raw = place.tags.get("opening_hours")
        if not raw:
            rows.outcome[f"{place.category}: no tag"] += 1
            continue
        try:
            parsed = parse_hours.parse(raw)
        except parse_hours.UnsupportedHours:
            rows.outcome[f"{place.category}: unparsed"] += 1
            rows.rejected[raw] += 1
            continue
        weekly, exceptions = parse_hours.materialize(parsed, snapshot, end, public_holidays)
        rows.weekly.extend((place.osm_id, r) for r in weekly)
        rows.exceptions.extend((place.osm_id, e) for e in exceptions)
        rows.outcome[f"{place.category}: parsed"] += 1
    return rows


# --- writing to the database ---------------------------------------------------------------------


def load(
    conn: psycopg.Connection,
    city: CityDefinition,
    snapshot: date,
    boundary: BaseGeometry,
    extract: Extract,
    hours: HoursRows,
) -> None:
    with conn.cursor() as cur:
        city_id = cur.execute(
            """
            INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date, bbox,
                                routing_graph)
            VALUES (%s, %s, %s, %s, %s, %s, ST_GeogFromWKB(%s), %s)
            ON CONFLICT (slug) DO UPDATE SET
              name = EXCLUDED.name, country = EXCLUDED.country, timezone = EXCLUDED.timezone,
              currency = EXCLUDED.currency, snapshot_date = EXCLUDED.snapshot_date,
              bbox = EXCLUDED.bbox, routing_graph = EXCLUDED.routing_graph
            RETURNING id
            """,
            (
                city.slug,
                city.name,
                city.country,
                city.timezone,
                currency_for_country(city.country, snapshot),
                snapshot,
                shapely.box(*boundary.bounds).wkb,
                city.routing_graph,
            ),
        ).fetchone()[0]  # type: ignore[index]

        _load_places(cur, city_id, extract.places)
        place_ids: dict[str, object] = dict(
            cur.execute("SELECT osm_id, id FROM places WHERE city_id = %s", (city_id,)).fetchall()
        )
        _load_hours(cur, place_ids, hours)
        _load_features(cur, city_id, extract.features)


def _load_places(cur: psycopg.Cursor[Any], city_id: object, places: list[Place]) -> None:
    cur.execute(
        """
        CREATE TEMP TABLE stage_places (
          osm_id text, name text, category text, location bytea,
          visit_min int, visit_max int, hours_raw text, tags jsonb
        ) ON COMMIT DROP
        """
    )
    with cur.copy(
        "COPY stage_places (osm_id, name, category, location, visit_min, visit_max, hours_raw,"
        " tags) FROM STDIN"
    ) as copy:
        for p in places:
            visit = VISIT_MINUTES[p.category]
            copy.write_row(
                (
                    p.osm_id,
                    p.name,
                    p.category,
                    p.point.wkb,
                    visit.min_minutes,
                    visit.max_minutes,
                    p.tags.get("opening_hours"),
                    json.dumps(p.tags),
                )
            )
    cur.execute(
        """
        INSERT INTO places (city_id, osm_id, name, category, location, visit_min_minutes,
                            visit_max_minutes, opening_hours_raw, osm_tags)
        SELECT %s, osm_id, name, category, ST_GeogFromWKB(location), visit_min, visit_max,
               hours_raw, tags
        FROM stage_places
        ON CONFLICT (city_id, osm_id) DO UPDATE SET
          name = EXCLUDED.name, category = EXCLUDED.category, location = EXCLUDED.location,
          visit_min_minutes = EXCLUDED.visit_min_minutes,
          visit_max_minutes = EXCLUDED.visit_max_minutes,
          opening_hours_raw = EXCLUDED.opening_hours_raw, osm_tags = EXCLUDED.osm_tags
        """,
        (city_id,),
    )
    # Places that left the extract. Fails loudly, by design, if a saved trip still references one.
    cur.execute(
        "DELETE FROM places WHERE city_id = %s AND osm_id NOT IN (SELECT osm_id FROM stage_places)",
        (city_id,),
    )
    # Dropped now, not only at commit, so a second load in the same transaction can stage again.
    cur.execute("DROP TABLE stage_places")


def _load_hours(cur: psycopg.Cursor[Any], place_ids: dict[str, object], hours: HoursRows) -> None:
    ids = list(place_ids.values())
    # Hours a live lookup found (source 'verification') survive a rebuild.
    cur.execute("DELETE FROM opening_hours WHERE source = 'osm' AND place_id = ANY(%s)", (ids,))
    cur.execute(
        "DELETE FROM opening_hours_exceptions WHERE source = 'osm' AND place_id = ANY(%s)", (ids,)
    )
    with cur.copy(
        "COPY opening_hours (place_id, weekday, opens, closes, crosses_midnight, valid_from,"
        " valid_to) FROM STDIN"
    ) as copy:
        for osm_id, r in hours.weekly:
            copy.write_row(
                (
                    place_ids[osm_id],
                    r.weekday,
                    r.span.opens,
                    r.span.closes,
                    r.span.crosses_midnight,
                    r.valid_from,
                    r.valid_to,
                )
            )
    with cur.copy(
        "COPY opening_hours_exceptions (place_id, exception_date, is_closed, opens, closes,"
        " crosses_midnight, source) FROM STDIN"
    ) as copy:
        for osm_id, e in hours.exceptions:
            span = e.span
            copy.write_row(
                (
                    place_ids[osm_id],
                    e.day,
                    span is None,
                    span.opens if span else None,
                    span.closes if span else None,
                    span.crosses_midnight if span else False,
                    "osm",
                )
            )


def _load_features(
    cur: psycopg.Cursor[Any],
    city_id: object,
    features: list[tuple[str, str, bytes]],
) -> None:
    cur.execute("DELETE FROM osm_features WHERE city_id = %s", (city_id,))
    cur.execute(
        "CREATE TEMP TABLE stage_features (osm_id text, kind text, geom bytea) ON COMMIT DROP"
    )
    with cur.copy("COPY stage_features (osm_id, kind, geom) FROM STDIN") as copy:
        for row in _dedupe(features):
            copy.write_row(row)
    cur.execute(
        """
        INSERT INTO osm_features (city_id, osm_id, kind, geom)
        SELECT %s, osm_id, kind, ST_GeogFromWKB(geom) FROM stage_features
        """,
        (city_id,),
    )
    cur.execute("DROP TABLE stage_features")


def _dedupe(features: list[tuple[str, str, bytes]]) -> Iterator[tuple[str, str, bytes]]:
    # A closed footway is both a way and an area; keep the first copy of each (osm_id, kind).
    seen: set[tuple[str, str]] = set()
    for osm_id, kind, geom in features:
        if (osm_id, kind) not in seen:
            seen.add((osm_id, kind))
            yield osm_id, kind, geom


# --- CLI -----------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("city", help="a city slug (backend/pipeline/cities.py)")
    parser.add_argument(
        "--snapshot-date",
        type=date.fromisoformat,
        required=True,
        help="the date the extract was downloaded (data/raw/SNAPSHOT.md)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    try:
        city: CityDefinition = city_definition(args.city)
    except KeyError as exc:
        raise SystemExit(exc.args[0]) from None
    assert city.extract is not None, "curated cities have an extract"
    pbf = RAW_DATA / city.extract
    started = clock.monotonic()

    logger.info("finding the %s boundary in %s", city.boundary_name, pbf.name)
    boundary = find_boundary(pbf, city)
    logger.info("reading features inside it")
    extract = read_extract(pbf, boundary)
    hours = build_hours(extract.places, city, args.snapshot_date)

    with psycopg.connect(sync_database_url()) as conn:
        load(conn, city, args.snapshot_date, boundary, extract, hours)

    report(extract, hours)
    logger.info("done in %.0fs", clock.monotonic() - started)


def report(extract: Extract, hours: HoursRows) -> None:
    by_category = Counter(p.category for p in extract.places)
    logger.info("places: %d  %s", len(extract.places), dict(sorted(by_category.items())))
    logger.info("features: %s", dict(sorted(Counter(k for _, k, _ in extract.features).items())))
    logger.info("opening hours by category:")
    for category in sorted(by_category):
        counts = {o: hours.outcome[f"{category}: {o}"] for o in ("parsed", "unparsed", "no tag")}
        share = counts["parsed"] / by_category[category]
        logger.info("  %-10s %s  -> %.0f%% schedulable", category, counts, share * 100)
    if hours.rejected:
        logger.info("most common unparsed values:")
        for raw, n in hours.rejected.most_common(10):
            logger.info("  %4d  %s", n, raw)


if __name__ == "__main__":
    main()
