"""PlaceRepository: the read side of the place data. All retrieval SQL lives here (spec: module
boundaries), for any city.

One statement per search combines meaning (vector distance on the description embedding), location
(PostGIS distance), category, aspect floors and the opening-hours rule, as the spec's hybrid query.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg
from psycopg import sql

from backend.names import name_score, normalize_name
from backend.pipeline.parse_hours import ExceptionRow, TimeSpan, WeeklyRow
from backend.retrieval.queries import PlaceHit, PlaceQuery, QueryEmbedder


class UnknownCity(LookupError):
    pass


@dataclass
class PlaceHours:
    weekly: list[WeeklyRow] = field(default_factory=list)
    exceptions: list[ExceptionRow] = field(default_factory=list)


@dataclass(frozen=True)
class PlaceIdentity:
    id: str
    name: str
    lat: float
    lon: float
    city: str  # the city's name
    country: str  # ISO 3166-1 alpha-2
    website: str | None
    address: str | None


@dataclass(frozen=True)
class CityInfo:
    slug: str
    name: str
    country: str
    timezone: str
    lat: float | None
    lon: float | None


@dataclass(frozen=True)
class CatalogPoint:
    geonames_id: int
    name: str
    region: str | None
    country: str
    lat: float
    lon: float


class PlaceRepository:
    def __init__(self, conn: psycopg.Connection[Any], embedder: QueryEmbedder | None = None):
        self.conn = conn
        self.embedder = embedder

    def search(self, query: PlaceQuery) -> list[PlaceHit]:
        """Ranked places for one query: by meaning when it has text, else nearest first (else by
        name). Each hit says why it was retrieved."""
        city_id, kind = self._city(query.city)
        vector = None
        if query.text:
            if self.embedder is None:
                raise ValueError("a text query needs an embedder")
            vector = _vector_literal(self.embedder.embed(query.text))

        where: list[sql.Composable] = [sql.SQL("p.city_id = %(city)s")]
        params: dict[str, Any] = {"city": city_id, "limit": query.limit}
        if query.categories:
            where.append(sql.SQL("p.category = ANY(%(categories)s)"))
            params["categories"] = list(query.categories)
        if query.include_ids:
            where.append(sql.SQL("p.id = ANY(%(include)s::uuid[])"))
            params["include"] = list(query.include_ids)
        if query.exclude_ids:
            where.append(sql.SQL("p.id <> ALL(%(exclude)s::uuid[])"))
            params["exclude"] = list(query.exclude_ids)
        # In a city built on demand most places have no OSM hours: they're offered anyway, and get
        # looked up before solving, or planned at typical hours, flagged (8b.5).
        if query.require_hours and kind != "on_demand":
            where.append(
                sql.SQL(
                    "(p.category = 'hotel'"
                    " OR EXISTS (SELECT 1 FROM opening_hours h WHERE h.place_id = p.id))"
                )
            )
        if vector is not None:
            where.append(sql.SQL("p.embedding IS NOT NULL"))
            params["q"] = vector
        if query.area is not None:
            where.append(sql.SQL("ST_DWithin(p.location, %(centre)s::geography, %(radius)s)"))
            params["centre"] = f"SRID=4326;POINT({query.area.lon} {query.area.lat})"
            params["radius"] = query.area.radius_m
        for i, (aspect, floor) in enumerate(query.min_aspects):
            where.append(
                sql.SQL(
                    "EXISTS (SELECT 1 FROM place_aspects a WHERE a.place_id = p.id"
                    " AND a.aspect = %({a})s AND a.score >= %({f})s)"
                ).format(a=sql.SQL(f"aspect{i}"), f=sql.SQL(f"floor{i}"))
            )
            params[f"aspect{i}"], params[f"floor{i}"] = aspect, floor

        similarity = (
            sql.SQL("1 - (p.embedding <=> %(q)s::vector)")
            if vector is not None
            else sql.SQL("NULL")
        )
        distance = (
            sql.SQL("ST_Distance(p.location, %(centre)s::geography)")
            if query.area is not None
            else sql.SQL("NULL")
        )
        if vector is not None:
            order = sql.SQL("p.embedding <=> %(q)s::vector")
        elif query.area is not None:
            order = sql.SQL("p.location <-> %(centre)s::geography")
        else:
            order = sql.SQL("p.name, p.id")

        statement = sql.SQL(
            """
            SELECT p.id::text, p.name, p.category,
                   ST_Y(p.location::geometry), ST_X(p.location::geometry),
                   {similarity}, {distance}, p.description,
                   p.visit_min_minutes, p.visit_max_minutes, p.price_minor,
                   coalesce((SELECT jsonb_object_agg(a.aspect, a.score) FROM place_aspects a
                             WHERE a.place_id = p.id), '{{}}'::jsonb),
                   (p.category = 'venue' AND EXISTS (
                       SELECT 1 FROM osm_features f WHERE f.city_id = p.city_id
                       AND f.kind = 'bar' AND f.osm_id = p.osm_id)) AS bar
            FROM places p
            WHERE {where}
            ORDER BY {order}
            LIMIT %(limit)s
            """
        ).format(
            similarity=similarity,
            distance=distance,
            where=sql.SQL(" AND ").join(where),
            order=order,
        )
        with self.conn.transaction():
            # Keep scanning the HNSW index until LIMIT rows pass the filters, instead of returning
            # fewer (pgvector >= 0.8). Without it, a filtered vector search can come up short.
            self.conn.execute("SET LOCAL hnsw.iterative_scan = strict_order")
            rows = self.conn.execute(statement, params).fetchall()
        return [_hit(row, query) for row in rows]

    def hours(self, place_ids: Sequence[str]) -> dict[str, PlaceHours]:
        """Each place's weekly opening rows and dated exceptions; places with none are absent."""
        result: dict[str, PlaceHours] = {}
        # A place's weekly hours come from one source: hours a live lookup corroborated, where
        # there are any, else OSM's (never a union of the two).
        for pid, weekday, opens, closes, crosses, valid_from, valid_to in self.conn.execute(
            "SELECT place_id::text, weekday, opens, closes, crosses_midnight, valid_from, valid_to"
            " FROM (SELECT *, rank() OVER (PARTITION BY place_id"
            "   ORDER BY array_position(ARRAY['verification', 'osm'], source)) AS r"
            "   FROM opening_hours WHERE place_id = ANY(%s::uuid[])) h"
            " WHERE r = 1",
            (list(place_ids),),
        ):
            row = WeeklyRow(weekday, TimeSpan(opens, closes, crosses), valid_from, valid_to)
            result.setdefault(pid, PlaceHours()).weekly.append(row)
        # A date can carry exceptions from several sources; only the most trusted one counts
        # (manual over verification over OSM), so a verified closure isn't unioned with OSM hours.
        for pid, day, closed, opens, closes, crosses in self.conn.execute(
            "SELECT place_id::text, exception_date, is_closed, opens, closes, crosses_midnight"
            " FROM (SELECT *, rank() OVER (PARTITION BY place_id, exception_date"
            "   ORDER BY array_position(ARRAY['manual', 'verification', 'osm'], source)) AS r"
            "   FROM opening_hours_exceptions WHERE place_id = ANY(%s::uuid[])) e"
            " WHERE r = 1",
            (list(place_ids),),
        ):
            span = None if closed else TimeSpan(opens, closes, crosses)
            result.setdefault(pid, PlaceHours()).exceptions.append(ExceptionRow(day, span))
        return result

    def hourless(self, place_ids: Sequence[str]) -> dict[str, datetime | None]:
        """The places with no weekly hours from any source, and when a lookup last ran for each
        (None: never)."""
        rows = self.conn.execute(
            "SELECT p.id::text, p.hours_checked_at FROM places p WHERE p.id = ANY(%s::uuid[])"
            " AND NOT EXISTS (SELECT 1 FROM opening_hours h WHERE h.place_id = p.id)",
            (list(place_ids),),
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def mark_hours_checked(self, place_ids: Sequence[str]) -> None:
        """Record that a lookup ran for these places, found or not."""
        if place_ids:
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE places SET hours_checked_at = now() WHERE id = ANY(%s::uuid[])",
                    (list(place_ids),),
                )

    def identities(self, place_ids: Sequence[str]) -> dict[str, PlaceIdentity]:
        """What a live check needs to find each place on the web: its city, country and own site.
        The address is OSM's `addr:full`, else street and house number as tagged, in no
        particular country's order."""
        rows = self.conn.execute(
            "SELECT p.id::text, p.name, ST_Y(p.location::geometry), ST_X(p.location::geometry),"
            " c.name, c.country,"
            " coalesce(p.osm_tags->>'website', p.osm_tags->>'contact:website', p.osm_tags->>'url'),"
            " coalesce(p.osm_tags->>'addr:full', nullif(concat_ws(', ',"
            "   p.osm_tags->>'addr:street', p.osm_tags->>'addr:housenumber'), ''))"
            " FROM places p JOIN cities c ON c.id = p.city_id WHERE p.id = ANY(%s::uuid[])",
            (list(place_ids),),
        ).fetchall()
        return {r[0]: PlaceIdentity(*r) for r in rows}

    def travel_seconds(
        self, place_ids: Sequence[str], mode: str = "walk"
    ) -> dict[tuple[str, str], int]:
        """Stored travel times between every pair of these places that has one."""
        rows = self.conn.execute(
            "SELECT origin_id::text, dest_id::text, seconds FROM travel_times"
            " WHERE mode = %(mode)s AND origin_id = ANY(%(ids)s::uuid[])"
            " AND dest_id = ANY(%(ids)s::uuid[])",
            {"mode": mode, "ids": list(place_ids)},
        ).fetchall()
        return {(a, b): s for a, b, s in rows}

    def unrouted(self, place_ids: Sequence[str]) -> set[str]:
        """The places whose city has no walking graph (built on demand): their walking times
        are estimated from distance, never routed."""
        rows = self.conn.execute(
            "SELECT p.id::text FROM places p JOIN cities c ON c.id = p.city_id"
            " WHERE p.id = ANY(%s::uuid[]) AND c.routing_graph IS NULL",
            (list(place_ids),),
        ).fetchall()
        return {r[0] for r in rows}

    def city_slug(self, name: str, country: str | None = None) -> str | None:
        """The loaded city a traveler means by `name` ("New Orleans", "new-orleans"), in `country`
        (ISO code) if they gave one, or None."""
        rows = self.conn.execute(
            "SELECT slug, name FROM cities WHERE %(c)s::text IS NULL OR country = %(c)s",
            {"c": country},
        ).fetchall()
        wanted = normalize_name(name)
        for slug, city_name in rows:
            if wanted in (normalize_name(slug), normalize_name(city_name)):
                return str(slug)
        return None

    def city_currency(self, slug: str) -> str:
        """The ISO 4217 code a loaded city's prices are in."""
        row = self.conn.execute("SELECT currency FROM cities WHERE slug = %s", (slug,)).fetchone()
        if row is None:
            raise UnknownCity(slug)
        return str(row[0])

    def city_info(self, slug: str) -> "CityInfo":
        """A loaded city's name, country, timezone and centre (decision 13: transfers between
        legs). The centre is its boundary's, else the middle of its places."""
        row = self.conn.execute(
            "SELECT c.name, c.country, c.timezone,"
            " coalesce(ST_Y(ST_Centroid(c.bbox::geometry)), avg(ST_Y(p.location::geometry))),"
            " coalesce(ST_X(ST_Centroid(c.bbox::geometry)), avg(ST_X(p.location::geometry)))"
            " FROM cities c LEFT JOIN places p ON p.city_id = c.id"
            " WHERE c.slug = %s GROUP BY c.id",
            (slug,),
        ).fetchone()
        if row is None:
            raise UnknownCity(slug)
        name, country, timezone, lat, lon = row
        return CityInfo(slug, str(name), str(country), str(timezone), lat, lon)

    def catalog_city(self, geonames_id: int) -> "CatalogPoint | None":
        """A catalogue city by its GeoNames id: for cities the trip card or a suggestion named."""
        row = self.conn.execute(
            "SELECT geonames_id, name, region, country, lat, lon FROM city_catalog"
            " WHERE geonames_id = %s",
            (geonames_id,),
        ).fetchone()
        return None if row is None else CatalogPoint(*row)

    def locate(self, name: str, country: str | None) -> "CatalogPoint | None":
        """The catalogue city a traveler most likely means by `name` (most populous on ties), in
        `country` if given, without building it: for ordering legs and suggesting cities."""
        wanted = normalize_name(name)
        rows = self.conn.execute(
            "SELECT geonames_id, name, region, country, lat, lon, ascii_name FROM city_catalog"
            " WHERE (lower(name) = lower(%(n)s) OR lower(ascii_name) = lower(%(n)s))"
            " AND (%(c)s::text IS NULL OR country = %(c)s)"
            " ORDER BY population DESC LIMIT 5",
            {"n": name.strip(), "c": country},
        ).fetchall()
        for r in rows:
            if wanted in (normalize_name(r[1]), normalize_name(r[6])):
                return CatalogPoint(*r[:6])
        return None

    def city_names(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT name FROM cities ORDER BY name").fetchall()]

    def find_by_name(self, city: str, name: str, limit: int = 3) -> list[PlaceHit]:
        """Places in the city whose name matches `name` (backend/names.py), best match first.
        For resolving a must-include place the traveler named. Ignores the opening-hours rule:
        a named place must be found even if it can't be scheduled, so the plan can say why."""
        city_id = self._city_id(city)
        rows = self.conn.execute(
            "SELECT id::text, name FROM places WHERE city_id = %s", (city_id,)
        ).fetchall()
        scored = sorted(
            ((name_score(name, n), pid) for pid, n in rows if name_score(name, n) >= 85),
            key=lambda sp: -sp[0],
        )
        ids = [pid for _, pid in scored[:limit]]
        if not ids:
            return []
        hits = self.search(
            PlaceQuery(city=city, limit=len(ids), require_hours=False, include_ids=tuple(ids))
        )
        order = {pid: i for i, pid in enumerate(ids)}
        return sorted(hits, key=lambda h: order[h.id])

    def _city_id(self, slug: str) -> Any:
        return self._city(slug)[0]

    def _city(self, slug: str) -> tuple[Any, str]:
        """The city's id and kind (curated | on_demand)."""
        row = self.conn.execute("SELECT id, kind FROM cities WHERE slug = %s", (slug,)).fetchone()
        if row is None:
            raise UnknownCity(slug)
        return row[0], row[1]


def _hit(row: Sequence[Any], query: PlaceQuery) -> PlaceHit:
    (
        pid,
        name,
        category,
        lat,
        lon,
        similarity,
        distance,
        description,
        vmin,
        vmax,
        price,
        aspects,
        bar,
    ) = row
    aspect_scores = {k: float(v) for k, v in aspects.items()}
    return PlaceHit(
        id=pid,
        name=name,
        category=category,
        lat=lat,
        lon=lon,
        similarity=None if similarity is None else float(similarity),
        distance_m=None if distance is None else float(distance),
        description=description,
        visit_min_minutes=vmin,
        visit_max_minutes=vmax,
        price_minor=price,
        aspects=aspect_scores,
        reasons=_reasons(query, aspect_scores),
        bar=bool(bar),
    )


def _reasons(query: PlaceQuery, aspects: dict[str, float]) -> tuple[str, ...]:
    reasons = []
    if query.text:
        reasons.append(f"matched: {query.text}")
    for aspect, floor in query.min_aspects:
        reasons.append(f"{aspect} {aspects[aspect]:+.2f} (wanted >= {floor:+.2f})")
    if query.area is not None:
        reasons.append(f"within {query.area.radius_m:.0f} m")
    return tuple(reasons)


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"
