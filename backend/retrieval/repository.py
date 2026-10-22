"""PlaceRepository: the read side of the place data. All retrieval SQL lives here (spec: module
boundaries), for any city.

One statement per search combines meaning (vector distance on the description embedding), location
(PostGIS distance), category, aspect floors and the opening-hours rule, as the spec's hybrid query.
"""

from collections.abc import Sequence
from typing import Any

import psycopg
from psycopg import sql

from backend.retrieval.queries import PlaceHit, PlaceQuery, QueryEmbedder


class UnknownCity(LookupError):
    pass


class PlaceRepository:
    def __init__(self, conn: psycopg.Connection[Any], embedder: QueryEmbedder | None = None):
        self.conn = conn
        self.embedder = embedder

    def search(self, query: PlaceQuery) -> list[PlaceHit]:
        """Ranked places for one query: by meaning when it has text, else nearest first (else by
        name). Each hit says why it was retrieved."""
        city_id = self._city_id(query.city)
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
        if query.exclude_ids:
            where.append(sql.SQL("p.id <> ALL(%(exclude)s::uuid[])"))
            params["exclude"] = list(query.exclude_ids)
        if query.require_hours:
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
                   p.visit_min_minutes, p.visit_max_minutes, p.price_cents,
                   coalesce((SELECT jsonb_object_agg(a.aspect, a.score) FROM place_aspects a
                             WHERE a.place_id = p.id), '{{}}'::jsonb)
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

    def _city_id(self, slug: str) -> Any:
        row = self.conn.execute("SELECT id FROM cities WHERE slug = %s", (slug,)).fetchone()
        if row is None:
            raise UnknownCity(slug)
        return row[0]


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
        price_cents=price,
        aspects=aspect_scores,
        reasons=_reasons(query, aspect_scores),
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
