"""Dev portal data (decision 12, part 2), admins only.

GET /admin/cities                     every city with its data quality and trips planned
GET /admin/leaderboard?period=7d|30d|all
    the most-planned cities in the period, and the cities travelers asked for that Waypoint
    couldn't plan well (unsupported, failed, or only a basic plan): what to build next
"""

import json
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import SignedIn, require_admin
from backend.db.session import get_session

router = APIRouter(prefix="/admin")
Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[SignedIn, Depends(require_admin)]

Period = Literal["7d", "30d", "all"]
LEADERS = 20


class CityStat(BaseModel):
    slug: str
    name: str
    country: str  # ISO 3166-1 alpha-2
    kind: Literal["curated", "on_demand"]
    snapshot_date: date
    walking_routes: bool  # a routing graph, so real walking times (else estimated)
    places: int
    with_hours: int
    with_wikivoyage: int
    embedded: int
    trips_planned: int
    last_planned_at: datetime | None


class Leader(BaseModel):
    slug: str
    name: str
    country: str
    trips: int


class Unmet(BaseModel):
    city: str  # as the traveler wrote it
    requests: int
    latest: datetime


class Leaderboard(BaseModel):
    period: Period
    trips_planned: int
    leaders: list[Leader]
    unmet: list[Unmet]


@router.get("/cities")
async def cities(_: Admin, session: Session) -> list[CityStat]:
    rows = (
        await session.execute(
            text(
                """
                SELECT c.slug, c.name, c.country, c.kind, c.snapshot_date,
                       c.routing_graph IS NOT NULL AS walking_routes,
                       coalesce(p.places, 0) AS places, coalesce(p.with_hours, 0) AS with_hours,
                       coalesce(p.with_wikivoyage, 0) AS with_wikivoyage,
                       coalesce(p.embedded, 0) AS embedded,
                       coalesce(t.trips, 0) AS trips_planned, t.last_at AS last_planned_at
                FROM cities c
                LEFT JOIN (
                    SELECT city_id, count(*) AS places,
                           count(*) FILTER (WHERE EXISTS (
                               SELECT 1 FROM opening_hours h WHERE h.place_id = places.id
                           )) AS with_hours,
                           count(*) FILTER (WHERE description_source = 'wikivoyage')
                               AS with_wikivoyage,
                           count(*) FILTER (WHERE embedding IS NOT NULL) AS embedded
                    FROM places GROUP BY city_id
                ) p ON p.city_id = c.id
                LEFT JOIN (
                    SELECT city_id, count(*) AS trips, max(created_at) AS last_at
                    FROM trips WHERE outcome = 'planned' GROUP BY city_id
                ) t ON t.city_id = c.id
                ORDER BY c.country, c.name
                """
            )
        )
    ).all()
    return [CityStat.model_validate(r._mapping) for r in rows]


@router.get("/leaderboard")
async def leaderboard(_: Admin, session: Session, period: Period = "30d") -> Leaderboard:
    since = _since(period)
    leaders = (
        await session.execute(
            text(
                "SELECT c.slug, c.name, c.country, count(*) AS trips FROM trips t"
                " JOIN cities c ON c.id = t.city_id"
                " WHERE t.outcome = 'planned' AND t.created_at >= :since"
                " GROUP BY c.id ORDER BY trips DESC, c.name LIMIT :n"
            ),
            {"since": since, "n": LEADERS},
        )
    ).all()
    planned = await session.scalar(
        text("SELECT count(*) FROM trips WHERE outcome = 'planned' AND created_at >= :since"),
        {"since": since},
    )
    # Requests Waypoint couldn't plan well, by the city the traveler named (the parse stage's
    # constraints). A request that never named a city has no parsed constraints and is skipped.
    misses = (
        await session.execute(
            text(
                "SELECT t.created_at, e.payload->>'detail' AS parsed FROM trips t"
                " JOIN trip_events e ON e.trip_id = t.id AND e.event_type = 'parsed'"
                " WHERE t.created_at >= :since AND (t.outcome = 'unsupported_city'"
                "   OR t.status = 'failed' OR t.mode = 'basic')"
            ),
            {"since": since},
        )
    ).all()
    unmet: dict[str, Unmet] = {}
    for at, parsed in misses:
        city = _city(parsed)
        if city is None:
            continue
        key = city.lower()
        seen = unmet.get(key)
        if seen is None:
            unmet[key] = Unmet(city=city, requests=1, latest=at)
        else:
            seen.requests += 1
            seen.latest = max(seen.latest, at)
    return Leaderboard(
        period=period,
        trips_planned=planned or 0,
        leaders=[Leader.model_validate(r._mapping) for r in leaders],
        unmet=sorted(unmet.values(), key=lambda u: (-u.requests, u.city))[:LEADERS],
    )


def _since(period: Period) -> datetime:
    if period == "all":
        return datetime(1970, 1, 1, tzinfo=UTC)
    return datetime.now(UTC) - timedelta(days=7 if period == "7d" else 30)


def _city(parsed: str | None) -> str | None:
    """The city in a parse event's detail (the constraints as JSON), if it is that."""
    try:
        value = json.loads(parsed or "").get("city")
    except (ValueError, AttributeError):
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


class CatalogHit(BaseModel):
    geonames_id: int
    name: str
    region: str | None
    country: str
    population: int
    entry: str | None  # the slug of its city entry, if one is defined
    loaded: bool  # already in the database as a city


class CatalogCountry(BaseModel):
    country: str  # ISO 3166-1 alpha-2
    cities: int


@router.get("/catalog/countries")
async def catalog_countries(_: Admin, session: Session) -> list[CatalogCountry]:
    """Every country in the catalog with how many cities it has, most first: the build picker's
    country filter."""
    rows = (
        await session.execute(
            text(
                "SELECT country, count(*) AS cities FROM city_catalog"
                " GROUP BY country ORDER BY cities DESC, country"
            )
        )
    ).all()
    return [CatalogCountry.model_validate(r._mapping) for r in rows]


@router.get("/catalog")
async def catalog(
    _: Admin, session: Session, q: str = "", country: str | None = None, limit: int = 20
) -> list[CatalogHit]:
    """World cities (GeoNames) whose name starts with `q`, most populous first, filtered by
    country, with whether each is already defined or loaded. For picking cities to build."""
    rows = (
        await session.execute(
            text(
                "SELECT k.geonames_id, k.name, k.region, k.country, k.population,"
                " s.slug AS entry, c.id IS NOT NULL AS loaded"
                " FROM city_catalog k"
                " LEFT JOIN city_sources s ON s.geonames_id = k.geonames_id"
                " LEFT JOIN cities c ON c.slug = s.slug"
                "   OR (c.country = k.country AND lower(c.name) = lower(k.name))"
                " WHERE (lower(k.ascii_name) LIKE :q OR lower(k.name) LIKE :q)"
                " AND (CAST(:country AS text) IS NULL OR k.country = :country)"
                " ORDER BY k.population DESC LIMIT :n"
            ),
            {
                "q": q.strip().lower().replace("%", "") + "%",
                "country": country.upper() if country else None,
                "n": max(1, min(limit, 100)),
            },
        )
    ).all()
    return [CatalogHit.model_validate(r._mapping) for r in rows]
