"""The trip card's catalogue (decision 13): finding real countries and cities, for anyone.

    GET /places/search?q=                    countries, then cities, matching what's typed
    GET /countries/{code}/cities?notable=5   a country's best-known cities (the card's tags)
    GET /countries/{code}/cities/search?q=   cities in a country, for the card's "+" tag
    GET /countries/{code}/suggestions?...    cities to suggest beside the chosen ones

Only places in the catalogue (GeoNames cities1000) are offered, so the card can only ever send a
real country and city. The notable cities and suggestions come from the country's research
(backend/suggestions/research.py), fetched from Wikivoyage and Wikidata the first time a country
is asked for and kept; when that fails they fall back to population. No model is called here.
"""

import unicodedata
from functools import lru_cache
from typing import Annotated, Any

import httpx
import psycopg
from babel import Locale
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.currency import money_view
from backend.db.session import get_session, sync_database_url
from backend.suggestions import research, score

router = APIRouter()
Session = Annotated[AsyncSession, Depends(get_session)]
_http = httpx.Client(timeout=10)
# Babel's regions that aren't countries: unknown, outlying Oceania, EU, eurozone, UN, pseudo.
NOT_COUNTRIES = frozenset({"ZZ", "QO", "EU", "EZ", "UN", "XA", "XB"})


class CountryHit(BaseModel):
    kind: str = "country"
    code: str
    name: str


class CityHit(BaseModel):
    kind: str = "city"
    geonames_id: int
    name: str
    region: str | None
    country: str
    country_name: str
    population: int


class NotableCities(BaseModel):
    country: str
    name: str
    notable: list[CityHit]


class CardSuggestion(BaseModel):
    geonames_id: int
    name: str
    region: str | None
    country: str
    reasons: str
    nights: int
    travel: dict[str, Any] | None  # mode, minutes, from_name, price (estimated, per traveler)
    day_trip_from: str | None
    loaded: bool
    matched: list[str]
    sources: list[str]


class CardSuggestions(BaseModel):
    nights_left: int
    min: int
    max: int
    cities: list[CardSuggestion]


@lru_cache
def _countries() -> dict[str, str]:
    """ISO alpha-2 code -> English name."""
    return {
        code: name
        for code, name in Locale("en").territories.items()
        if len(code) == 2 and code.isalpha() and code not in NOT_COUNTRIES
    }


def _fold(s: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch)
    ).casefold()


@router.get("/places/search")
async def search(
    session: Session, q: Annotated[str, Query(max_length=80)] = "", limit: int = 8
) -> list[CountryHit | CityHit]:
    """Countries whose name contains `q`, then cities whose name starts with it (most populous
    first). Accents and case are ignored."""
    wanted = _fold(q.strip())
    if not wanted:
        return []
    limit = max(1, min(limit, 20))
    names = _countries()
    with_cities = set(
        (await session.execute(text("SELECT DISTINCT country FROM city_catalog"))).scalars()
    )
    countries = sorted(
        (
            CountryHit(code=code, name=name)
            for code, name in names.items()
            if code in with_cities and wanted in _fold(name)
        ),
        key=lambda c: (_fold(c.name).find(wanted), c.name),
    )[:3]
    cities = await _cities(session, wanted, None, limit - len(countries))
    return [*countries, *cities]


@router.get("/countries/{code}/cities")
async def notable_cities(code: str, notable: int = 5) -> NotableCities:
    """The country's best-known cities: Wikivoyage's own list, by how many Wikipedias cover each,
    then by population."""
    country = _country(code)
    picked = await run_in_threadpool(_notable, country, max(1, min(notable, 12)))
    name = _countries()[country]
    return NotableCities(
        country=country,
        name=name,
        notable=[
            CityHit(
                geonames_id=c.geonames_id,
                name=c.name,
                region=c.region,
                country=c.country,
                country_name=name,
                population=c.population,
            )
            for c in picked
        ],
    )


@router.get("/countries/{code}/cities/search")
async def country_cities(
    code: str, session: Session, q: Annotated[str, Query(max_length=80)] = "", limit: int = 10
) -> list[CityHit]:
    country = _country(code)
    wanted = _fold(q.strip())
    if not wanted:
        return []
    return await _cities(session, wanted, country, max(1, min(limit, 30)))


@router.get("/countries/{code}/suggestions")
async def card_suggestions(
    code: str,
    fixed: str = "",
    interests: str = "",
    nights: int = 3,
    fewest: Annotated[int, Query(alias="min")] = 1,
    most: Annotated[int, Query(alias="max")] = 3,
) -> CardSuggestions:
    """Cities to suggest beside `fixed` (catalogue ids, comma-separated) for the trip card, from
    the country's research, scored by route and the `interests` words. Reasons are Wikivoyage's
    own opening lines; no model is called."""
    country = _country(code)
    try:
        ids = [int(i) for i in fixed.split(",") if i.strip()]
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "fixed: catalogue ids") from None
    words = [w.strip() for w in interests.split(",") if w.strip()]
    low, high = sorted((min(4, max(1, fewest)), min(4, max(1, most))))
    nights = max(1, nights)
    picked = await run_in_threadpool(_suggest, country, ids, words, nights, (low, high))
    return CardSuggestions(nights_left=nights, min=low, max=high, cities=picked)


def _country(code: str) -> str:
    country = code.upper()
    if country not in _countries():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such country")
    return country


async def _cities(
    session: AsyncSession, wanted: str, country: str | None, limit: int
) -> list[CityHit]:
    if limit <= 0:
        return []
    rows = (
        await session.execute(
            text(
                "SELECT geonames_id, name, region, country, population FROM city_catalog"
                " WHERE (lower(ascii_name) LIKE :q OR lower(name) LIKE :q)"
                " AND (CAST(:country AS text) IS NULL OR country = :country)"
                " ORDER BY population DESC LIMIT :n"
            ),
            {"q": wanted.replace("%", "") + "%", "country": country, "n": limit},
        )
    ).all()
    names = _countries()
    return [
        CityHit(
            geonames_id=r.geonames_id,
            name=r.name,
            region=r.region,
            country=r.country,
            country_name=names.get(r.country, r.country),
            population=r.population,
        )
        for r in rows
    ]


def _notable(country: str, n: int) -> list[research.CatalogCity]:
    with psycopg.connect(sync_database_url()) as conn:
        picked = research.notable(conn, _http, country, n)
        conn.commit()
    return picked


def _suggest(
    country: str, ids: list[int], words: list[str], nights: int, slots: tuple[int, int]
) -> list[CardSuggestion]:
    with psycopg.connect(sync_database_url()) as conn:
        rows = research.country_cities(conn, _http, country)
        conn.commit()
        fixed = [
            score.FixedCity(int(r[0]), str(r[1]), float(r[2]), float(r[3]))
            for r in conn.execute(
                "SELECT geonames_id, name, lat, lon FROM city_catalog WHERE geonames_id = ANY(%s)",
                (ids,),
            ).fetchall()
        ]
        loaded = {
            int(r[0])
            for r in conn.execute(
                "SELECT k.geonames_id FROM city_catalog k JOIN cities c"
                " ON c.country = k.country AND lower(c.name) = lower(k.name)"
                " WHERE k.country = %s",
                (country,),
            ).fetchall()
        }
    picked = score.suggest(
        rows,
        fixed=fixed,
        country=country,
        interests_vector=None,
        nights_left=nights,
        slots=slots,
        exclude=set(ids),
        loaded=loaded,
        interests=words,
    )
    return [
        CardSuggestion(
            geonames_id=s.geonames_id,
            name=s.name,
            region=s.region,
            country=country,
            reasons=_first_sentence(s.lead),
            nights=s.nights,
            travel=None
            if s.travel is None
            else {
                "mode": s.travel.mode,
                "minutes": s.travel.minutes,
                "from_name": s.from_name,
                "price": money_view(
                    int(s.travel.price_usd * 100), "USD", home=None, rates=None, locale="en"
                ),
            },
            day_trip_from=s.day_trip_from,
            loaded=s.loaded,
            matched=s.matched,
            sources=s.sources,
        )
        for s in picked
    ]


def _first_sentence(lead: str) -> str:
    lead = " ".join(lead.split())
    end = lead.find(". ")
    return lead if end < 0 or end > 220 else lead[: end + 1]
