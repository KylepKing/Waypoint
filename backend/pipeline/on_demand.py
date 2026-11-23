"""Build a city that isn't curated, from live OpenStreetMap data (DECISIONS.md decision 8).

    python -m backend.pipeline.on_demand "Lisbon, Portugal"

    geocode   Nominatim: the place the name means, its country, centre, bounding box and OSM id
    timezone  from the centre, offline (timezonefinder), so it works anywhere
    places    Overpass: tourism, amenity, leisure and historic objects in the city's area, through
              the same category rules (osm_tags) as curated cities
    features  Overpass: major roads and footways, for the aspect scores
    load      the curated loader: places, opening hours (parse_hours), features
    describe  Wikivoyage (wikivoyage_api): the city's article and districts, live; each listing
              that matches a place becomes its description, as written (CC BY-SA, with the page
              URL). Every other place gets a description from its tags. Then aspects, embeddings

The city is saved with kind 'on_demand', its OSM id (so the next request for it in any language
finds it), its currency from the country, and no routing graph: walking times between its places
are estimates, and plans say so. Nothing here calls a model. Wikivoyage is optional: a city
without an article, or a build that can't reach it, still gets built.

Both services are free and keyless, with usage policies this respects: Nominatim allows at most one
request a second from an application that identifies itself (user_agent()) and asks that results be
cached (the city is saved, and never geocoded again by its OSM id); Overpass is shared, so a build
makes two queries and waits for them. Public Overpass servers are often busy (429, 502, 504, or a
"query timed out" remark with partial results), so each query tries OVERPASS_URLS in order, and
if all are busy, waits OVERPASS_RETRY_SECONDS and tries them once more, within the build's
deadline.
"""

import argparse
import logging
import math
import re
import time as clock
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import psycopg
import shapely
from pgvector.psycopg import register_vector

from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.pipeline import aspects
from backend.pipeline.cities import CityDefinition
from backend.pipeline.embed import document_text
from backend.pipeline.ingest_osm import Extract, Place, build_hours, load
from backend.pipeline.ingest_wikivoyage import osm_description
from backend.pipeline.osm_tags import (
    ATTRACTION_TOURISM,
    FOOTWAY,
    HOTEL_TOURISM,
    MAJOR_ROAD,
    NOT_A_POI,
    RESTAURANT_AMENITY,
    VENUE_AMENITY,
    line_feature_kind,
    place_category,
    point_feature_kinds,
)
from backend.pipeline.wikivoyage import Listing, PlaceRef, extract_listings, match, wikidata_tag
from backend.pipeline.wikivoyage_api import WikivoyageUnavailable, find_article, pages

logger = logging.getLogger(__name__)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "Waypoint/0.1 (travel planner; on-demand city build)"
# What Nominatim calls a settlement worth planning a trip in.
SETTLEMENT = {"city", "town", "village", "municipality", "suburb", "borough", "hamlet"}
# A whole country this small is a city to a traveler (Monaco, Vatican City).
SMALL_COUNTRY_KM = 30
# A boundary wider or taller than this holds far more than the city (Tokyo's reaches islands 1,000
# km away), so only the area around its centre is used.
MAX_AREA_KM = 60
CENTRE_KM = 12  # each way from the centre
# More restaurants than this and the city is dense: only its better-documented places are fetched,
# and street lines are skipped (there would be hundreds of thousands).
DENSE_RESTAURANTS = 2_500
MAX_PLACES = 2_500  # what a build can embed in its time; the most notable are kept
# How many of MAX_PLACES each category may take; what one leaves unused goes to the rest.
PLACE_SHARES = {"hotel": 0.15, "attraction": 0.35, "restaurant": 0.35, "venue": 0.15}
RELATION_AREA_OFFSET = 3_600_000_000  # Overpass area id = relation id + this
MIN_QUERY_SECONDS = 30  # don't start a query with less time than this left before the deadline
_sleep = clock.sleep  # tests replace it
# A server that hung is skipped this long (by this process), so it costs one timeout, not one per
# query. Busy servers (429, 504) answer at once and aren't skipped.
HUNG_SECONDS = 15 * 60
_hung: dict[str, float] = {}  # server url -> when to try it again


class BuildFailed(RuntimeError):
    """A service the build needs failed. Nothing is saved."""


@dataclass(frozen=True)
class Located:
    """A settlement the geocoder found for a name."""

    name: str
    display_name: str  # "Lisbon, Portugal": what to show when asking which one was meant
    country: str  # ISO 3166-1 alpha-2
    lat: float
    lon: float
    bbox: tuple[float, float, float, float]  # west, south, east, north
    osm_ref: str  # "relation/5400890": stable, so the city is found again in any language
    importance: float = 0.0  # Nominatim's 0..1 prominence, to tell a real alternative from noise
    wikidata: str = ""  # "Q597": the city's Wikidata item, if OSM names one (finds its Wikivoyage)
    boxed: bool = False  # its boundary is too big to use: `bbox` is the area around its centre

    @property
    def slug(self) -> str:
        """lisbon-pt: the name in ASCII, plus the country, so two Parises don't collide."""
        ascii_name = unicodedata.normalize("NFKD", self.name).encode("ascii", "ignore").decode()
        words = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")
        return f"{words or self.osm_ref.replace('/', '-')}-{self.country.lower()}"


Encode = Callable[[list[str]], Sequence[Sequence[float]]]  # document texts -> unit vectors
TimezoneAt = Callable[[float, float], str | None]  # (lat, lon) -> IANA name


def geocode(
    name: str, client: httpx.Client, limit: int = 5, country: str | None = None
) -> list[Located]:
    """Settlements matching `name` (in `country`, an ISO code, if given), best first."""
    try:
        response = client.get(
            NOMINATIM_URL,
            params={
                "q": name,
                "format": "jsonv2",
                "addressdetails": 1,
                "extratags": 1,
                "limit": limit,
                "accept-language": "en",
                **({"countrycodes": country.lower()} if country else {}),
            },
            headers={"User-Agent": user_agent()},
        )
        response.raise_for_status()
        results: list[dict[str, Any]] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BuildFailed(f"geocoding failed: {type(exc).__name__}") from exc
    found = []
    for r in results:
        code = (r.get("address") or {}).get("country_code")
        if not code or not r.get("osm_type"):
            continue
        south, north, west, east = (float(v) for v in r["boundingbox"])
        lat, lon = float(r["lat"]), float(r["lon"])
        size_km = max(_km_north(north - south), _km_east(east - west, lat))
        if not _is_settlement(r, size_km):
            continue
        boxed = size_km > MAX_AREA_KM
        if boxed:
            north, south = min(north, lat + CENTRE_KM / 111), max(south, lat - CENTRE_KM / 111)
            reach = CENTRE_KM / _km_east(1, lat)
            east, west = min(east, lon + reach), max(west, lon - reach)
        found.append(
            Located(
                name=r.get("name") or name,
                display_name=r.get("display_name") or name,
                country=code.upper(),
                lat=lat,
                lon=lon,
                bbox=(west, south, east, north),
                osm_ref=f"{r['osm_type']}/{r['osm_id']}",
                importance=float(r.get("importance") or 0.0),
                wikidata=wikidata_tag(r.get("extratags")),
                boxed=boxed,
            )
        )
    return found


def _is_settlement(result: dict[str, Any], size_km: float) -> bool:
    """A city by its own type, or by the place its boundary is linked to: OSM files Tokyo as a
    province and Kuala Lumpur as a state, each linked to its city. Or a country of city size."""
    kind = result.get("addresstype") or result.get("type")
    linked = (result.get("extratags") or {}).get("linked_place")
    if kind in SETTLEMENT or linked in SETTLEMENT:
        return True
    return kind == "country" and size_km <= SMALL_COUNTRY_KM


def _km_north(degrees: float) -> float:
    return degrees * 111


def _km_east(degrees: float, lat: float) -> float:
    return degrees * 111 * max(0.05, math.cos(math.radians(lat)))


def fetch_extract(located: Located, client: httpx.Client, deadline: float | None = None) -> Extract:
    """The city's places and aspect features from Overpass. Lines are optional: if that (larger)
    query fails, the city is still built, and aspects score from points alone."""
    extract = Extract()
    try:
        dense = _restaurants(located, client, deadline) > DENSE_RESTAURANTS
    except BuildFailed as exc:  # unknown: the dense query is the smaller one, so the safer one
        logger.warning("couldn't tell how dense %s is: %s", located.name, exc)
        dense = True
    for element in _overpass(_places_query(located, dense), client, deadline):
        tags = element.get("tags") or {}
        point = _point(element)
        if point is None:
            continue
        osm_id = f"{element['type']}/{element['id']}"
        category = place_category(tags)
        if category:
            extract.places.append(Place(osm_id, place_name(tags), category, point, tags))
        extract.features.extend((osm_id, kind, point.wkb) for kind in point_feature_kinds(tags))
    extract.places = most_notable(extract.places, located)
    if dense:
        logger.info("%s is dense: skipping street features", located.name)
        return extract
    if not _room(deadline, get_settings().on_demand_overpass_timeout_seconds):
        logger.warning("no time left for street features in %s", located.name)
        return extract
    try:
        for element in _overpass(_lines_query(located), client, deadline):
            kind = line_feature_kind(element.get("tags") or {})
            coords = [(p["lon"], p["lat"]) for p in element.get("geometry") or []]
            if kind and len(coords) >= 2:
                extract.features.append(
                    (f"way/{element['id']}", kind, shapely.LineString(coords).wkb)
                )
    except BuildFailed as exc:
        logger.warning("no street features for %s: %s", located.name, exc)
    return extract


def build_city(
    conn: psycopg.Connection[Any],
    located: Located,
    *,
    snapshot: date,
    client: httpx.Client,
    encode: Encode,
    model_name: str,
    timezone_at: TimezoneAt,
    deadline: float | None = None,
) -> dict[str, int]:
    """Fetch, load and prepare the city. Writes without committing: the caller commits once it
    succeeds, so a failed build leaves nothing behind. Returns counts for the report."""
    timezone = timezone_at(located.lat, located.lon)
    if timezone is None:
        raise BuildFailed(f"no timezone at {located.lat}, {located.lon}")
    city = CityDefinition(
        slug=located.slug,
        name=located.name,
        country=located.country,
        timezone=timezone,
        extract=None,
        boundary_name="",
        boundary_admin_level="",
        holiday_subdivision=None,
    )
    extract = fetch_extract(located, client, deadline)
    if not extract.places:
        raise BuildFailed(f"OpenStreetMap has no places to plan with in {located.display_name}")
    hours = build_hours(extract.places, city, snapshot)
    # No transaction block here: the caller commits (or rolls back) the whole build at once.
    load(conn, city, snapshot, shapely.box(*located.bbox), extract, hours)
    row = conn.execute(
        "UPDATE cities SET kind = 'on_demand', osm_ref = %s WHERE slug = %s RETURNING id",
        (located.osm_ref, city.slug),
    ).fetchone()
    assert row is not None
    city_id = row[0]
    from_wikivoyage = _wikivoyage(conn, city_id, located, client, deadline)
    described = _describe(conn, city_id, city.name)
    scored = aspects.compute(conn, city_id)
    embedded = embed_city(conn, city_id, encode, model_name)
    return {
        "places": len(extract.places),
        "with_hours": len({osm_id for osm_id, _ in hours.weekly}),
        "features": len(extract.features),
        "wikivoyage": from_wikivoyage,
        "described": described,
        "embedded": embedded,
        **{f"aspect_{k}": v for k, v in scored.items()},
    }


def embed_city(
    conn: psycopg.Connection[Any], city_id: object, encode: Encode, model_name: str
) -> int:
    """Embed every place in the city that has no embedding from this model yet."""
    register_vector(conn)
    rows = conn.execute(
        "SELECT id, name, category, description FROM places WHERE city_id = %s"
        " AND (embedding IS NULL OR embedding_model IS DISTINCT FROM %s) ORDER BY id",
        (city_id, model_name),
    ).fetchall()
    if not rows:
        return 0
    vectors = encode([document_text(name, cat, desc) for _, name, cat, desc in rows])
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE places SET embedding = %s, embedding_model = %s, embedded_at = now()"
            " WHERE id = %s",
            [(list(vector), model_name, row[0]) for row, vector in zip(rows, vectors, strict=True)],
        )
    return len(rows)


def _wikivoyage(
    conn: psycopg.Connection[Any],
    city_id: object,
    located: Located,
    client: httpx.Client,
    deadline: float | None,
) -> int:
    """Descriptions from the city's Wikivoyage listings, for the places they match, stored as
    written with their page URL and when they were fetched. If Wikivoyage fails partway, the
    listings already read are still used."""
    listings: list[Listing] = []
    agent = user_agent()
    try:
        title = find_article(
            located.name, located.lat, located.lon, located.wikidata, client, agent, deadline
        )
        if title is None:
            logger.info("no Wikivoyage article for %s", located.display_name)
            return 0
        for page, text in pages(title, client, agent, deadline):
            listings.extend(extract_listings(page, text))
    except WikivoyageUnavailable as exc:
        logger.warning("Wikivoyage for %s: %s (%d listings read)", located.name, exc, len(listings))
    if not listings:
        return 0
    rows = conn.execute(
        "SELECT id, name, ST_Y(location::geometry), ST_X(location::geometry), osm_tags"
        " FROM places WHERE city_id = %s",
        (city_id,),
    ).fetchall()
    refs = [PlaceRef(pid, name, lat, lon, wikidata_tag(tags)) for pid, name, lat, lon, tags in rows]
    matched = match(listings, refs)
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE places SET description = %s, description_source = 'wikivoyage',"
            " description_source_url = %s, description_retrieved_at = now() WHERE id = %s",
            [(listing.content, listing.url, pid) for pid, listing in matched.items()],
        )
    logger.info("Wikivoyage: %d listings, %d matched places", len(listings), len(matched))
    return len(matched)


def _describe(conn: psycopg.Connection[Any], city_id: object, city: str) -> int:
    """A plain description from tags for every place without one."""
    rows = conn.execute(
        "SELECT id, name, category, osm_tags FROM places"
        " WHERE city_id = %s AND description IS NULL",
        (city_id,),
    ).fetchall()
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE places SET description = %s, description_source = 'osm',"
            " description_source_url = NULL WHERE id = %s",
            [(osm_description(name, cat, tags, city), pid) for pid, name, cat, tags in rows],
        )
    return len(rows)


def place_name(tags: Mapping[str, str]) -> str:
    """The local name, or the English one when the local name has no Latin letters ("東京タワー" ->
    "Tokyo Tower"), so a traveler can read it and Wikivoyage listings and searches can match it."""
    name, english = tags["name"], tags.get("name:en")
    latin = any(unicodedata.name(ch, "").startswith("LATIN") for ch in name)
    return english if english and not latin else name


def most_notable(places: list[Place], located: Located) -> list[Place]:
    """At most MAX_PLACES, keeping each category's share: the best documented (Wikidata, then
    opening hours and a website), and among equals those nearest the centre."""
    if len(places) <= MAX_PLACES:
        return places

    def rank(place: Place) -> tuple[float, float]:
        t = place.tags
        known = 3 * ("wikidata" in t) + 2 * ("opening_hours" in t)
        known += ("website" in t) or ("contact:website" in t)
        here = place.point.centroid
        east = (here.x - located.lon) * _km_east(1, located.lat) / 111
        away = math.hypot(here.y - located.lat, east)
        return (-known, away)

    ordered = sorted(places, key=rank)
    kept: list[Place] = []
    for category, share in PLACE_SHARES.items():
        kept += [p for p in ordered if p.category == category][: int(share * MAX_PLACES)]
    chosen = {id(p) for p in kept}
    rest = [p for p in ordered if id(p) not in chosen]
    return kept + rest[: MAX_PLACES - len(kept)]


def _restaurants(located: Located, client: httpx.Client, deadline: float | None) -> int:
    """How many named restaurants the area has: how dense it is, before fetching everything."""
    setup, where = _area(located)
    timeout = get_settings().on_demand_overpass_timeout_seconds
    query = (
        f"[out:json][timeout:{timeout}];{setup}"
        f'node["amenity"="restaurant"]["name"]{where};out count;'
    )
    for element in _overpass(query, client, deadline, rounds=1):
        if element.get("type") == "count":
            return int((element.get("tags") or {}).get("total") or 0)
    return 0


def _area(located: Located) -> tuple[str, str]:
    """An Overpass statement setting up the city's area, and the filter that uses it. A relation
    is the city's own boundary; anything else, or a boundary too big to use, its bounding box."""
    kind, _, osm_id = located.osm_ref.partition("/")
    if kind == "relation" and not located.boxed:
        return f"area(id:{RELATION_AREA_OFFSET + int(osm_id)})->.city;", "(area.city)"
    west, south, east, north = located.bbox
    return "", f"({south},{west},{north},{east})"


def _places_query(located: Located, dense: bool = False) -> str:
    setup, where = _area(located)
    if dense:  # tens of thousands of places: the sights, and what has hours or a Wikidata item
        sights = "|".join(sorted(HOTEL_TOURISM | ATTRACTION_TOURISM))
        eat = "|".join(sorted(RESTAURANT_AMENITY | VENUE_AMENITY))
        return (
            f"[out:json][timeout:{get_settings().on_demand_overpass_timeout_seconds}];{setup}("
            f'nwr["tourism"~"^({sights})$"]["name"]{where};'
            f'nwr["amenity"~"^({eat})$"]["name"]["opening_hours"]{where};'
            f'nwr["amenity"~"^({eat})$"]["name"]["wikidata"]{where};'
            f'nwr["leisure"]["name"]["wikidata"]{where};'
            f'nwr["historic"]["name"]{where};'
            ");out center tags;"
        )
    skip = "|".join(sorted(NOT_A_POI))
    return (
        f"[out:json][timeout:{get_settings().on_demand_overpass_timeout_seconds}];{setup}("
        f'nwr["tourism"]{where};'
        f'nwr["amenity"]["amenity"!~"^({skip})$"]{where};'
        f'nwr["leisure"]{where};'
        f'nwr["historic"]{where};'
        ");out center tags;"
    )


def _lines_query(located: Located) -> str:
    setup, where = _area(located)
    kinds = sorted(MAJOR_ROAD | {f"{k}_link" for k in MAJOR_ROAD} | FOOTWAY)
    return (
        f"[out:json][timeout:{get_settings().on_demand_overpass_timeout_seconds}];{setup}"
        f'way["highway"~"^({"|".join(kinds)})$"]{where};out geom;'
    )


def _overpass(
    query: str, client: httpx.Client, deadline: float | None = None, rounds: int = 2
) -> list[dict[str, Any]]:
    """The query's elements, from the first Overpass server that answers it in full. A server
    that is busy or times out is skipped; a query it rejects (400) is our bug, so it stops. When
    every server is busy, one more round after a pause, if the deadline leaves room."""
    settings = get_settings()
    problems: list[str] = []
    for attempt in range(rounds):
        if attempt:
            if not _room(deadline, settings.overpass_retry_seconds + MIN_QUERY_SECONDS):
                break
            _sleep(settings.overpass_retry_seconds)
        for url in settings.overpass_urls:
            if not _room(deadline, MIN_QUERY_SECONDS):
                problems.append("out of time")
                break
            if clock.monotonic() < _hung.get(url, 0.0):
                problems.append(f"{httpx.URL(url).host}: hung recently")
                continue
            elements = _ask(url, query, client, problems, deadline)
            if elements is not None:
                return elements
    raise BuildFailed("every Overpass server failed: " + "; ".join(problems))


def _ask(
    url: str,
    query: str,
    client: httpx.Client,
    problems: list[str],
    deadline: float | None = None,
) -> list[dict[str, Any]] | None:
    """One server's full answer, or None (with the problem noted) if it couldn't give one. Never
    waits past the deadline."""
    patience = get_settings().on_demand_overpass_timeout_seconds + 30.0
    wait = patience if deadline is None else min(patience, deadline - clock.monotonic())
    try:
        response = client.post(
            url, data={"data": query}, headers={"User-Agent": user_agent()}, timeout=wait
        )
        if response.status_code == 400:
            raise BuildFailed(f"Overpass rejected the query: {response.text[:200]}")
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        problems.append(f"{httpx.URL(url).host}: {type(exc).__name__}")
        if isinstance(exc, httpx.TimeoutException):
            _hung[url] = clock.monotonic() + HUNG_SECONDS
        return None
    remark = str(body.get("remark") or "")
    if "error" in remark.lower():  # e.g. "runtime error: Query timed out": results are partial
        problems.append(f"{httpx.URL(url).host}: {remark[:80]}")
        return None
    elements: list[dict[str, Any]] = body.get("elements") or []
    return elements


def user_agent() -> str:
    """USER_AGENT, with the operator's contact (API_CONTACT) when one is set."""
    contact = get_settings().api_contact.strip()
    return f"{USER_AGENT[:-1]}; {contact})" if contact else USER_AGENT


def _room(deadline: float | None, seconds: float) -> bool:
    return deadline is None or deadline - clock.monotonic() >= seconds


def _point(element: dict[str, Any]) -> shapely.Point | None:
    """A node's position, or the centre Overpass gives for a way or relation."""
    where = element if element.get("type") == "node" else element.get("center")
    if not where or "lat" not in where or "lon" not in where:
        return None
    return shapely.Point(float(where["lon"]), float(where["lat"]))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("name", help='the city, as a traveler would write it: "Lisbon, Portugal"')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from sentence_transformers import SentenceTransformer
    from timezonefinder import TimezoneFinder

    settings = get_settings()
    started = clock.monotonic()
    with httpx.Client(timeout=settings.on_demand_overpass_timeout_seconds + 30) as client:
        found = geocode(args.name, client)
        if not found:
            raise SystemExit(f"no city called {args.name!r} on OpenStreetMap")
        located = found[0]
        for other in found[1:]:
            logger.info("also matched: %s", other.display_name)
        logger.info("building %s (%s) as %s", located.display_name, located.osm_ref, located.slug)

        model = SentenceTransformer(settings.embedding_model, device="cpu")
        finder = TimezoneFinder()

        def encode(texts: list[str]) -> Sequence[Sequence[float]]:
            vectors = model.encode(
                texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False
            )
            return [list(map(float, v)) for v in vectors]

        with psycopg.connect(sync_database_url()) as conn:
            counts = build_city(
                conn,
                located,
                snapshot=date.today(),
                client=client,
                encode=encode,
                model_name=settings.embedding_model,
                timezone_at=lambda lat, lon: finder.timezone_at(lat=lat, lng=lon),
            )
    for key, value in counts.items():
        logger.info("%-20s %d", key, value)
    logger.info("done in %.0fs", clock.monotonic() - started)


if __name__ == "__main__":
    main()
