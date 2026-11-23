"""The cities travel guides recommend in a country (plan A15): decision 10's "internal list per
country", kept in country_research so suggestions and the trip card's notable cities are cheap.

    country_cities   the country's researched cities, read from country_research, or fetched when
                     missing or expired: the English Wikivoyage country article's "Cities" and
                     "Other destinations" lists, each linked title matched to the catalogue
                     (city_catalog, same country, by name, the most populous on ties), with the
                     city article's lead paragraph and its Wikidata sitelink count (notability)
    notable          the country's best-known cities for the trip card: Wikivoyage's "Cities" by
                     sitelinks, then the catalogue by population

Only catalogue cities in the right country are kept, so a made-up city is impossible. Embeddings are
left empty here; the worker fills them (score.embed_missing). Runs in the api process too, so this
imports only what the api image has (no mwparserfromhell: links are read with a regex).

Wikimedia's etiquette, as in pipeline/wikivoyage_api: identify the client, one request at a time,
one retry after the pause a 429 or maxlag answer asks for. A first fetch is a handful of requests;
a failed one falls back to what is kept, even expired, else to nothing. Wikivoyage text is CC BY-SA
4.0: each row keeps its page URLs in `sources`. The caller commits.
"""

import logging
import re
import time as clock
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from urllib.parse import quote

import httpx
import psycopg
from babel import Locale
from psycopg.types.json import Jsonb

from backend.config import get_settings

logger = logging.getLogger(__name__)

API_URL = "https://en.wikivoyage.org/w/api.php"
WIKIDATA_URL = "https://www.wikidata.org/w/api.php"
PAGE_URL = "https://en.wikivoyage.org/wiki/"
USER_AGENT = "Waypoint/0.1 (travel planner; country research)"
REQUEST_SECONDS = 10
RETRY_CAP_SECONDS = 10
MAX_TITLES = 40  # a country article lists about 9 cities and 9 other destinations
EXTRACTS_PER_REQUEST = 20  # the API's limit for intro extracts
ENTITIES_PER_REQUEST = 50
LEAD_CHARS = 1000
PARTIAL_DAYS = 1  # kept this long when the leads or sitelinks couldn't be fetched
SECTIONS = {"cities": "city", "other destinations": "other_destination"}
# Sitelinks that are not a Wikipedia language edition.
NOT_WIKIPEDIA = frozenset(
    {"commonswiki", "specieswiki", "metawiki", "wikidatawiki", "mediawikiwiki", "sourceswiki"}
)
_sleep = clock.sleep  # tests replace it


class ResearchUnavailable(RuntimeError):
    """Wikivoyage or Wikidata failed; the caller falls back to what is kept."""


@dataclass(frozen=True)
class ResearchCity:
    geonames_id: int
    name: str
    region: str | None
    lat: float
    lon: float
    population: int
    listed_as: str  # city, other_destination
    rank: int  # order in its list, from 1
    sitelinks: int | None
    lead: str | None
    embedding: list[float] | None
    wikivoyage_title: str | None
    sources: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CatalogCity:
    geonames_id: int
    name: str
    region: str | None
    country: str
    lat: float
    lon: float
    population: int


def user_agent() -> str:
    """USER_AGENT, with the operator's contact (API_CONTACT) when one is set."""
    contact = get_settings().api_contact.strip()
    return f"{USER_AGENT[:-1]}; {contact})" if contact else USER_AGENT


def country_name(country: str) -> str | None:
    """The country's English name, as Wikivoyage titles it ("Myanmar (Burma)" -> "Myanmar")."""
    name = Locale("en").territories.get(country.upper())
    return re.sub(r"\s*\(.*\)$", "", name) if name else None


# --- reading and keeping ---------------------------------------------------------------------


def country_cities(
    conn: psycopg.Connection[Any], http: httpx.Client, country: str, *, max_age_days: int = 90
) -> list[ResearchCity]:
    """The country's researched cities, "Cities" first then "Other destinations", each in list
    order. Fetched when none are kept or they are older than `max_age_days`; when the fetch fails,
    whatever is kept (even expired), else an empty list. Never raises for network errors."""
    code = country.upper()
    kept, fresh = _read(conn, code, max_age_days)
    if kept and fresh:
        return kept
    try:
        found, complete = _research(conn, http, code)
    except ResearchUnavailable as exc:
        logger.info("country research for %s failed: %s; using what is kept", code, exc)
        return kept
    days = max_age_days if complete else PARTIAL_DAYS
    _save(conn, code, found, days)
    return _read(conn, code, max_age_days)[0]


def _read(
    conn: psycopg.Connection[Any], country: str, max_age_days: int
) -> tuple[list[ResearchCity], bool]:
    """The kept rows, and whether every one is still fresh."""
    rows = conn.execute(
        "SELECT r.geonames_id, r.name, c.region, c.lat, c.lon, c.population, r.listed_as, r.rank,"
        " r.sitelinks, r.lead, r.embedding::real[], r.wikivoyage_title, r.sources,"
        " r.expires_at > now() AND r.fetched_at > now() - make_interval(days => %s)"
        " FROM country_research r JOIN city_catalog c ON c.geonames_id = r.geonames_id"
        " WHERE r.country = %s ORDER BY r.listed_as <> 'city', r.rank",
        (max_age_days, country),
    ).fetchall()
    cities = [
        ResearchCity(
            geonames_id=int(r[0]),
            name=r[1],
            region=r[2],
            lat=float(r[3]),
            lon=float(r[4]),
            population=int(r[5]),
            listed_as=r[6],
            rank=int(r[7]),
            sitelinks=r[8],
            lead=r[9],
            embedding=[float(x) for x in r[10]] if r[10] is not None else None,
            wikivoyage_title=r[11],
            sources=list(r[12] or []),
        )
        for r in rows
    ]
    return cities, all(r[13] for r in rows)


def _save(
    conn: psycopg.Connection[Any], country: str, cities: list[ResearchCity], days: int
) -> None:
    """Replace the country's rows with `cities`, keeping each embedding while its lead is the
    same."""
    for city in cities:
        conn.execute(
            "INSERT INTO country_research (country, geonames_id, name, wikivoyage_title,"
            " listed_as, rank, sitelinks, lead, sources, fetched_at, expires_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, now(), now() + %s)"
            " ON CONFLICT (country, geonames_id) DO UPDATE SET name = EXCLUDED.name,"
            " wikivoyage_title = EXCLUDED.wikivoyage_title, listed_as = EXCLUDED.listed_as,"
            " rank = EXCLUDED.rank, sitelinks = EXCLUDED.sitelinks, lead = EXCLUDED.lead,"
            " sources = EXCLUDED.sources, fetched_at = EXCLUDED.fetched_at,"
            " expires_at = EXCLUDED.expires_at,"
            " embedding = CASE WHEN country_research.lead IS NOT DISTINCT FROM EXCLUDED.lead"
            " THEN country_research.embedding END",
            (
                country,
                city.geonames_id,
                city.name,
                city.wikivoyage_title,
                city.listed_as,
                city.rank,
                city.sitelinks,
                city.lead,
                Jsonb(city.sources),
                timedelta(days=days),
            ),
        )
    conn.execute(
        "DELETE FROM country_research WHERE country = %s AND NOT (geonames_id = ANY(%s))",
        (country, [c.geonames_id for c in cities]),
    )


# --- researching -----------------------------------------------------------------------------


def _research(
    conn: psycopg.Connection[Any], http: httpx.Client, country: str
) -> tuple[list[ResearchCity], bool]:
    """The country's listed cities from Wikivoyage and Wikidata, and whether the leads and
    sitelinks were fetched too. Raises ResearchUnavailable when the article can't be read."""
    name = country_name(country)
    if not name:
        raise ResearchUnavailable(f"no English name for {country}")
    ua = user_agent()
    article, wikitext = _article(http, name, ua)
    listed = parse_listed(wikitext)[:MAX_TITLES]
    matched = match_catalog(conn, country, [title for title, _ in listed])
    complete = True
    titles = [t for t, _ in listed if t in matched]
    try:
        leads, items = _extracts(http, titles, ua)
        sitelinks = _sitelinks(http, sorted(set(items.values())), ua)
    except ResearchUnavailable as exc:
        logger.info("leads or sitelinks for %s failed: %s; kept briefly", country, exc)
        leads, items, sitelinks, complete = {}, {}, {}, False
    cities: list[ResearchCity] = []
    seen: set[int] = set()
    ranks: dict[str, int] = {}
    for title, listed_as in listed:
        hit = matched.get(title)
        if hit is None or hit.geonames_id in seen:
            continue
        seen.add(hit.geonames_id)
        ranks[listed_as] = ranks.get(listed_as, 0) + 1
        item = items.get(title)
        cities.append(
            ResearchCity(
                geonames_id=hit.geonames_id,
                name=hit.name,
                region=hit.region,
                lat=hit.lat,
                lon=hit.lon,
                population=hit.population,
                listed_as=listed_as,
                rank=ranks[listed_as],
                sitelinks=sitelinks.get(item) if item else None,
                lead=leads.get(title),
                embedding=None,
                wikivoyage_title=title,
                sources=[page_url(title), page_url(article)],
            )
        )
    return cities, complete


def page_url(title: str) -> str:
    return PAGE_URL + quote(title.replace(" ", "_"), safe="/:(),'")


_HEADING = re.compile(r"^(={2,6})\s*(.*?)\s*\1\s*$", re.MULTILINE)
_LINK = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\[\]|]*)?(?:\|[^\[\]]*)?\]\]")


def parse_listed(wikitext: str) -> list[tuple[str, str]]:
    """(title, "city" | "other_destination") for each list item of the article's "Cities" and
    "Other destinations" sections, in order: the item's first link, which is the place (later links
    in its description are not). Links to other namespaces ("File:", "w:") are skipped."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    headings = list(_HEADING.finditer(wikitext))
    for i, heading in enumerate(headings):
        listed_as = SECTIONS.get(heading.group(2).strip().lower())
        if len(heading.group(1)) != 2 or listed_as is None:
            continue
        end = next((h.start() for h in headings[i + 1 :] if len(h.group(1)) == 2), len(wikitext))
        for line in wikitext[heading.end() : end].splitlines():
            if not line.lstrip().startswith(("*", "#")):
                continue
            for link in _LINK.finditer(line):
                title = link.group(1).replace("_", " ").strip()
                if not title or ":" in title:
                    continue
                title = title[0].upper() + title[1:]
                if title not in seen:
                    seen.add(title)
                    found.append((title, listed_as))
                break
    return found


def match_catalog(
    conn: psycopg.Connection[Any], country: str, titles: Iterable[str]
) -> dict[str, CatalogCity]:
    """Each title's catalogue city in the country, by normalized name ("Nara (city)" is Nara), the
    most populous of those with the name. Titles that aren't a catalogue city are left out."""
    bases = {title: re.sub(r"\s*\(.*\)$", "", title) for title in titles}
    variants = sorted({v for b in bases.values() for v in (b.lower(), _fold(b).lower())})
    if not variants:
        return {}
    rows = conn.execute(
        "SELECT geonames_id, name, ascii_name, region, country, lat, lon, population"
        " FROM city_catalog WHERE country = %(c)s"
        " AND (lower(name) = ANY(%(v)s) OR lower(ascii_name) = ANY(%(v)s))"
        " ORDER BY population DESC, geonames_id",
        {"c": country, "v": variants},
    ).fetchall()
    best: dict[str, CatalogCity] = {}
    for r in rows:
        city = CatalogCity(int(r[0]), r[1], r[3], r[4], float(r[5]), float(r[6]), int(r[7]))
        for key in (normalize(r[1]), normalize(r[2])):
            best.setdefault(key, city)  # rows come most populous first
    return {t: best[normalize(b)] for t, b in bases.items() if normalize(b) in best}


def _article(http: httpx.Client, name: str, ua: str) -> tuple[str, str]:
    """The country article's title (after redirects) and wikitext."""
    body = _get(
        http,
        API_URL,
        {
            "action": "query",
            "titles": name,
            "redirects": 1,
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
        },
        ua,
    )
    for page in (body.get("query") or {}).get("pages") or []:
        revisions = page.get("revisions") or []
        if revisions and not page.get("missing"):
            return str(page["title"]), str(revisions[0]["slots"]["main"]["content"])
    raise ResearchUnavailable(f"no Wikivoyage article for {name}")


def _extracts(
    http: httpx.Client, titles: list[str], ua: str
) -> tuple[dict[str, str], dict[str, str]]:
    """Each title's lead paragraph and Wikidata item, keyed by the title as asked for."""
    leads: dict[str, str] = {}
    items: dict[str, str] = {}
    for start in range(0, len(titles), EXTRACTS_PER_REQUEST):
        chunk = titles[start : start + EXTRACTS_PER_REQUEST]
        params: dict[str, Any] = {
            "action": "query",
            "titles": "|".join(chunk),
            "redirects": 1,
            "prop": "extracts|pageprops",
            "exintro": 1,
            "explaintext": 1,
            "exlimit": EXTRACTS_PER_REQUEST,
            "ppprop": "wikibase_item",
        }
        renamed: dict[str, str] = {}
        pages: dict[str, dict[str, Any]] = {}
        resume: dict[str, Any] = {}
        while True:
            body = _get(http, API_URL, {**params, **resume}, ua)
            query = body.get("query") or {}
            for hop in [*(query.get("normalized") or []), *(query.get("redirects") or [])]:
                renamed[str(hop["from"])] = str(hop["to"])
            for page in query.get("pages") or []:
                merged = pages.setdefault(str(page["title"]), {})
                merged.update({k: v for k, v in page.items() if v})
            resume = body.get("continue") or {}
            if not resume:
                break
        for title in chunk:
            final = title
            for _hop in range(3):  # normalized, then redirected
                final = renamed.get(final, final)
            page = pages.get(final) or {}
            if page.get("extract"):
                leads[title] = _trim(str(page["extract"]))
            item = (page.get("pageprops") or {}).get("wikibase_item")
            if item:
                items[title] = str(item)
    return leads, items


def _sitelinks(http: httpx.Client, items: list[str], ua: str) -> dict[str, int]:
    """Each Wikidata item's number of Wikipedia language editions."""
    counts: dict[str, int] = {}
    for start in range(0, len(items), ENTITIES_PER_REQUEST):
        chunk = items[start : start + ENTITIES_PER_REQUEST]
        body = _get(
            http,
            WIKIDATA_URL,
            {"action": "wbgetentities", "ids": "|".join(chunk), "props": "sitelinks"},
            ua,
        )
        for item, entity in (body.get("entities") or {}).items():
            links = (entity or {}).get("sitelinks") or {}
            counts[str(item)] = sum(
                1 for site in links if site.endswith("wiki") and site not in NOT_WIKIPEDIA
            )
    return counts


def _trim(text: str) -> str:
    """The lead's opening paragraphs, cut at a sentence end within LEAD_CHARS."""
    text = re.sub(r"\n+", "\n", text.strip())
    if len(text) <= LEAD_CHARS:
        return text
    cut = text[:LEAD_CHARS]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return cut[: end + 1] if end > 0 else cut


# --- names -----------------------------------------------------------------------------------
# backend.names.normalize_name, without its rapidfuzz import, which the api image doesn't have.

_FOLD = str.maketrans(
    {"đ": "d", "ð": "d", "ø": "o", "ł": "l", chr(0x131): "i", "þ": "th", "æ": "ae", "œ": "oe"}
)


def _fold(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize(name: str) -> str:
    """Like backend.names.normalize_name: accents folded, case and punctuation ignored."""
    text = _fold(name).casefold().translate(_FOLD)
    text = text.replace("&", " and ").replace("#", " number ").replace("'s", "s")
    text = re.sub(r"[\W_]+", " ", text)
    text = re.sub(r"^the ", "", text.strip())
    return re.sub(r"\s+", " ", text).strip()


# --- the trip card's notable cities ------------------------------------------------------------


def notable(
    conn: psycopg.Connection[Any], http: httpx.Client, country: str, n: int = 5
) -> list[CatalogCity]:
    """The country's `n` best-known cities: Wikivoyage's "Cities" by fame (Wikidata sitelinks
    and population, blended: a Wikivoyage page can be linked to a narrower item, such as Tokyo's
    23 wards with 18 sitelinks, and must not sink a city of ten million), then the rest of the
    catalogue by population. Population alone when the research fails; never raises for
    network errors."""
    code = country.upper()
    research = country_cities(conn, http, code)
    cities = [c for c in research if c.listed_as == "city"]
    top_links = max((c.sitelinks or 0 for c in cities), default=0) or 1
    top_pop = max((c.population for c in cities), default=0) or 1

    def fame(c: ResearchCity) -> float:
        return 0.6 * (c.sitelinks or 0) / top_links + 0.4 * c.population / top_pop

    listed = sorted(cities, key=lambda c: (-fame(c), c.rank))
    chosen = [
        CatalogCity(c.geonames_id, c.name, c.region, code, c.lat, c.lon, c.population)
        for c in listed[:n]
    ]
    if len(chosen) < n:
        taken = {c.geonames_id for c in chosen}
        rows = conn.execute(
            "SELECT geonames_id, name, region, country, lat, lon, population FROM city_catalog"
            " WHERE country = %s ORDER BY population DESC, geonames_id LIMIT %s",
            (code, n + len(taken)),
        ).fetchall()
        for r in rows:
            if len(chosen) >= n:
                break
            if int(r[0]) not in taken:
                chosen.append(
                    CatalogCity(int(r[0]), r[1], r[2], r[3], float(r[4]), float(r[5]), int(r[6]))
                )
    return chosen


# --- the API -------------------------------------------------------------------------------------


def _get(http: httpx.Client, url: str, params: dict[str, Any], ua: str) -> dict[str, Any]:
    """The API's answer. A lagged or rate-limited one is tried once more after a pause."""
    try:
        return _get_once(http, url, params, ua)
    except _Busy as busy:
        _sleep(min(busy.retry_after, RETRY_CAP_SECONDS))
        try:
            return _get_once(http, url, params, ua)
        except _Busy as again:
            raise ResearchUnavailable(str(again)) from again


class _Busy(Exception):
    def __init__(self, problem: str, retry_after: float):
        super().__init__(problem)
        self.retry_after = retry_after


def _get_once(http: httpx.Client, url: str, params: dict[str, Any], ua: str) -> dict[str, Any]:
    host = httpx.URL(url).host
    try:
        response = http.get(
            url,
            params={**params, "format": "json", "formatversion": 2, "maxlag": 5},
            headers={"User-Agent": ua},
            timeout=REQUEST_SECONDS,
        )
        if response.status_code == 429:
            raise _Busy(f"{host}: 429", _retry_after(response))
        response.raise_for_status()
        body: dict[str, Any] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ResearchUnavailable(f"{host}: {type(exc).__name__}") from exc
    if "error" in body:
        code = (body["error"] or {}).get("code", "error")
        if code == "maxlag":
            raise _Busy(f"{host}: maxlag", _retry_after(response))
        raise ResearchUnavailable(f"{host}: {code}")
    return body


def _retry_after(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("Retry-After", 5)))
    except ValueError:
        return 5.0
