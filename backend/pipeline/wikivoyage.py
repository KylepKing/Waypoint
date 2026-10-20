"""Wikivoyage listings: read them from the dump, match them to OSM places. No database, no LLM."""

import bz2
import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import iterparse

import mwparserfromhell

from backend.names import name_score, spelling_score

LISTING_TEMPLATES = {"see", "do", "eat", "drink", "sleep", "buy", "go", "listing"}
WIKIVOYAGE_URL = "https://en.wikivoyage.org/wiki/"

MATCH_RADIUS_M = 300
MATCH_MIN_SCORE = 85
# Within a few doors, names only need to share words ("The Roosevelt" / "Roosevelt Hotel").
ADJACENT_M = 40
NO_COORDINATES_MIN_SCORE = 92  # a listing without coordinates must match one place this well


@dataclass(frozen=True)
class Listing:
    page: str
    kind: str  # see | do | eat | ...
    name: str
    alt: str
    lat: float | None
    lon: float | None
    content: str  # plain text, markup stripped

    @property
    def url(self) -> str:
        return WIKIVOYAGE_URL + self.page.replace(" ", "_")


@dataclass(frozen=True)
class PlaceRef:
    id: Any
    name: str
    lat: float
    lon: float


# --- reading the dump ----------------------------------------------------------------------------


def city_pages(dump: Path, city_page: str) -> Iterator[tuple[str, str]]:
    """(title, wikitext) for the city's article and its district subpages, skipping redirects."""
    with bz2.open(dump) as stream:
        for _, element in iterparse(stream):
            if not element.tag.endswith("}page"):
                continue
            ns = element.tag[: -len("page")]
            title = element.findtext(f"{ns}title") or ""
            if title == city_page or title.startswith(city_page + "/"):
                text = element.findtext(f"{ns}revision/{ns}text") or ""
                if not text.lstrip().lower().startswith("#redirect"):
                    yield title, text
            element.clear()


def extract_listings(page: str, wikitext: str) -> list[Listing]:
    listings = []
    for template in mwparserfromhell.parse(wikitext).filter_templates(recursive=True):
        kind = str(template.name).strip().lower()
        if kind not in LISTING_TEMPLATES:
            continue

        def param(key: str, template: Any = template) -> str:
            return str(template.get(key).value).strip() if template.has(key) else ""

        name = _plain(param("name"))
        content = _plain(param("content"))
        if name and content:
            listings.append(
                Listing(
                    page=page,
                    kind=kind,
                    name=name,
                    alt=_plain(param("alt")),
                    lat=_coordinate(param("lat")),
                    lon=_coordinate(param("long")),
                    content=content,
                )
            )
    return listings


def _plain(wikitext: str) -> str:
    text = mwparserfromhell.parse(wikitext).strip_code(normalize=True, collapse=True)
    return re.sub(r"\s+", " ", text).strip()


def _coordinate(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number != 0 else None


# --- matching ------------------------------------------------------------------------------------


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlambda = phi2 - phi1, math.radians(lon2 - lon1)
    h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def match(listings: Sequence[Listing], places: Sequence[PlaceRef]) -> dict[Any, Listing]:
    """place id -> its Wikivoyage listing. Each listing and each place is used at most once.

    With coordinates, a listing matches a similarly named place within MATCH_RADIUS_M. Without
    them, it needs a near-identical spelling (no shortened forms) that exactly one place has.
    """
    candidates: list[tuple[float, float, int, Any]] = []  # score, -distance, listing, place
    for i, listing in enumerate(listings):
        names = [n for n in (listing.name, listing.alt) if n]
        if listing.lat is None or listing.lon is None:
            close = [
                (score, place.id)
                for place in places
                if (score := max(spelling_score(n, place.name) for n in names))
                >= NO_COORDINATES_MIN_SCORE
            ]
            if len(close) == 1:
                candidates.append((close[0][0], 0.0, i, close[0][1]))
            continue
        for place in places:
            d = distance_m(listing.lat, listing.lon, place.lat, place.lon)
            if d > MATCH_RADIUS_M:
                continue
            score = max(name_score(n, place.name, adjacent=d <= ADJACENT_M) for n in names)
            if score >= MATCH_MIN_SCORE:
                candidates.append((score, -d, i, place.id))

    # Best name first, then nearest, then the fuller write-up (a district page and the city page
    # often list the same place, one of them in a single line).
    def rank(c: tuple[float, float, int, Any]) -> tuple[float, float, int]:
        return c[0], c[1], len(listings[c[2]].content)

    matched: dict[Any, Listing] = {}
    used: set[int] = set()
    for _, _, i, place_id in sorted(candidates, key=rank, reverse=True):
        if i not in used and place_id not in matched:
            matched[place_id] = listings[i]
            used.add(i)
    return matched
