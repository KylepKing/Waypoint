"""Scoring the researched cities as suggestions for a trip's open slots (plan A15): deterministic
and explainable, from city-level facts only, never place data, and with no model call.

    score = notability x interest fit x route fit x listed bonus (x a small loaded bonus)

    notability    Wikidata sitelinks against the country's best known (population when missing)
    interest fit  the lead's embedding against the traveler's interests, scaled within this set,
                  and which interest words the lead names
    route fit     how little the city adds to the trip's travel: the detour it adds between two
                  fixed cities in order, or the distance from the nearest one, against a range that
                  grows with the nights left. Far cities can still win on interest, with their
                  travel shown.
    listed bonus  Wikivoyage lists it among the country's "Cities" rather than "Other destinations"

Then diversity: no two suggestions within DIVERSE_KM, and none within SUBURB_KM of a fixed city.
A city within DAY_TRIP_MINUTES by ground of the nearest fixed city is also offered as a day trip
from it. Only researched cities can be suggested, and research only keeps catalogue cities.
"""

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any, Protocol

import psycopg

from backend.suggestions.research import ResearchCity
from backend.transfers.estimate import Point, TransferEstimate, distance_km, estimate

TOP = 8
DIVERSE_KM = 30.0  # the plan says about 40; Kyoto and Nara are 37 km apart and both belong
SUBURB_KM = 15.0  # this close to a fixed city it's part of it
DAY_TRIP_MINUTES = 60
RANGE_KM_PER_NIGHT = 100.0  # route fit halves at this many km of added travel per night left
LISTED_BONUS = {"city": 1.2, "other_destination": 1.0}
LOADED_BONUS = 1.1  # already built: planned in seconds, with the best data
MATCHED_INTEREST_WEIGHT = 0.5  # of the interest fit, when there are both words and a vector


class Anchor(Protocol):
    """A city already in the trip."""

    @property
    def geonames_id(self) -> int: ...
    @property
    def name(self) -> str: ...
    @property
    def lat(self) -> float: ...
    @property
    def lon(self) -> float: ...


@dataclass(frozen=True)
class FixedCity:
    geonames_id: int
    name: str
    lat: float
    lon: float


@dataclass(frozen=True)
class Suggestion:
    geonames_id: int
    name: str
    region: str | None
    lat: float
    lon: float
    score: float
    parts: dict[str, float]
    nights: int  # suggested
    travel: TransferEstimate | None  # from the nearest fixed city (None when nothing is fixed)
    from_name: str
    day_trip_from: str | None
    loaded: bool
    reasons: str = ""
    sources: list[str] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)  # the interests its lead names
    lead: str = ""  # Wikivoyage's lead paragraph, for the reasons call


def suggest(
    research: Sequence[ResearchCity],
    *,
    fixed: Sequence[Anchor],
    country: str,
    interests_vector: Sequence[float] | None,
    nights_left: int,
    slots: tuple[int, int],
    exclude: set[int],
    loaded: set[int],
    interests: Sequence[str] = (),
) -> list[Suggestion]:
    """The best TOP cities for the open slots, best first. `fixed` are the trip's cities in order,
    `slots` how many more the traveler wants (min, max), `exclude` cities never to suggest (already
    chosen or turned down), `loaded` cities already built, `interests` the traveler's words."""
    fixed_ids = {f.geonames_id for f in fixed}
    pool = [
        c
        for c in research
        if c.geonames_id not in exclude
        and c.geonames_id not in fixed_ids
        and all(distance_km(c.lat, c.lon, f.lat, f.lon) >= SUBURB_KM for f in fixed)
    ]
    if not pool:
        return []
    fame = _notability(pool)
    fit = _interest_fit(pool, interests_vector)
    words = [w for w in interests if w.strip()]
    range_km = RANGE_KM_PER_NIGHT * max(1, nights_left)
    nights = _nights(nights_left, slots)
    scored: list[Suggestion] = []
    for city in pool:
        matched = matched_interests(city.lead or "", words)
        word_fit = len(matched) / len(words) if words else None
        interest = _combine(fit.get(city.geonames_id), word_fit)
        extra = _added_km(city, fixed)
        route = 1.0 / (1.0 + extra / range_km)
        listed = LISTED_BONUS.get(city.listed_as, 1.0)
        is_loaded = city.geonames_id in loaded
        score = fame[city.geonames_id] * interest * route * listed
        score *= LOADED_BONUS if is_loaded else 1.0
        travel, origin = _travel(city, fixed, country)
        day_trip = (
            origin
            if travel is not None and travel.mode != "flight" and travel.minutes <= DAY_TRIP_MINUTES
            else None
        )
        scored.append(
            Suggestion(
                geonames_id=city.geonames_id,
                name=city.name,
                region=city.region,
                lat=city.lat,
                lon=city.lon,
                score=round(score, 4),
                parts={
                    "notability": round(fame[city.geonames_id], 4),
                    "interest": round(interest, 4),
                    "route": round(route, 4),
                    "added_km": round(extra, 1),
                    "listed": listed,
                    "loaded": LOADED_BONUS if is_loaded else 1.0,
                },
                nights=nights,
                travel=travel,
                from_name=origin or "",
                day_trip_from=day_trip,
                loaded=is_loaded,
                sources=list(city.sources),
                matched=matched,
                lead=city.lead or "",
            )
        )
    scored.sort(key=lambda s: (-s.score, s.name))
    picked: list[Suggestion] = []
    for s in scored:
        if all(distance_km(s.lat, s.lon, p.lat, p.lon) >= DIVERSE_KM for p in picked):
            picked.append(s)
        if len(picked) == TOP:
            break
    return picked


def matched_interests(lead: str, interests: Sequence[str]) -> list[str]:
    """The interests whose word (or its singular) the lead names: "temples" in "Buddhist temple"."""
    text = lead.casefold()
    found = []
    for interest in interests:
        word = interest.strip().casefold()
        stem = word[:-1] if len(word) > 3 and word.endswith("s") else word
        if stem and re.search(rf"\b{re.escape(stem)}", text):
            found.append(interest)
    return found


def _notability(pool: Sequence[ResearchCity]) -> dict[int, float]:
    """0.1-1: log sitelinks against the most in the set; log population (discounted) without."""
    top_links = max((c.sitelinks or 0 for c in pool), default=0)
    top_pop = max((c.population for c in pool), default=0)
    out: dict[int, float] = {}
    for c in pool:
        if c.sitelinks is not None and top_links > 0:
            value = math.log1p(c.sitelinks) / math.log1p(top_links)
        elif top_pop > 1:
            value = 0.6 * math.log1p(c.population) / math.log1p(top_pop)
        else:
            value = 0.5
        out[c.geonames_id] = max(0.1, value)
    return out


def _interest_fit(pool: Sequence[ResearchCity], vector: Sequence[float] | None) -> dict[int, float]:
    """0-1 similarity to the interests, scaled within the set (the best 1, the weakest 0): the
    embedding model's absolute range means little. Cities without an embedding get the middle."""
    if not vector:
        return {}
    sims = {c.geonames_id: _cosine(vector, c.embedding) for c in pool if c.embedding}
    if not sims:
        return {}
    low, high = min(sims.values()), max(sims.values())
    span = high - low
    return {
        c.geonames_id: ((sims[c.geonames_id] - low) / span if span > 0 else 1.0)
        if c.geonames_id in sims
        else 0.5
        for c in pool
    }


def _combine(vector_fit: float | None, word_fit: float | None) -> float:
    """The interest factor, 0.3-1: neutral (1) when there's nothing to compare."""
    if vector_fit is None and word_fit is None:
        return 1.0
    if vector_fit is None:
        value = word_fit or 0.0
    elif word_fit is None:
        value = vector_fit
    else:
        value = (1 - MATCHED_INTEREST_WEIGHT) * vector_fit + MATCHED_INTEREST_WEIGHT * word_fit
    return 0.3 + 0.7 * value


def _added_km(city: ResearchCity, fixed: Sequence[Anchor]) -> float:
    """The km the city adds to the trip: inserted between two consecutive fixed cities, or before
    the first or after the last; the cheapest. 0 when nothing is fixed."""
    if not fixed:
        return 0.0

    def d(a: Any, b: Any) -> float:
        return distance_km(a.lat, a.lon, b.lat, b.lon)

    options = [d(city, f) for f in (fixed[0], fixed[-1])]
    options += [d(a, city) + d(city, b) - d(a, b) for a, b in pairwise(fixed)]
    return max(0.0, min(options))


def _travel(
    city: ResearchCity, fixed: Sequence[Anchor], country: str
) -> tuple[TransferEstimate | None, str | None]:
    """The transfer from the nearest fixed city, and that city's name."""
    if not fixed:
        return None, None
    near = min(fixed, key=lambda f: distance_km(city.lat, city.lon, f.lat, f.lon))
    return estimate(Point(near.lat, near.lon, country), Point(city.lat, city.lon, country)), (
        near.name
    )


def _nights(nights_left: int, slots: tuple[int, int]) -> int:
    """The nights left shared over the middle of the slots wanted, 1 to 3 each."""
    middle = max(1.0, (slots[0] + slots[1]) / 2)
    return max(1, min(3, max(1, nights_left), round(nights_left / middle)))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


# --- the worker's part -------------------------------------------------------------------------


def embed_missing(
    conn: psycopg.Connection[Any],
    rows: Sequence[ResearchCity],
    encode_documents: Callable[[list[str]], Sequence[Sequence[float]]],
) -> list[ResearchCity]:
    """`rows` with every missing embedding filled from the city's name and lead (embedded as a
    document, like places), and stored. Rows without a lead stay without. The caller commits."""
    todo = [r for r in rows if r.embedding is None and r.lead]
    if not todo:
        return list(rows)
    vectors = encode_documents([f"{r.name}: {r.lead}" for r in todo])
    filled: dict[int, list[float]] = {}
    for row, vector in zip(todo, vectors, strict=True):
        values = [float(x) for x in vector]
        filled[row.geonames_id] = values
        conn.execute(
            "UPDATE country_research SET embedding = %s::real[]::vector WHERE geonames_id = %s",
            (values, row.geonames_id),
        )
    return [
        replace(r, embedding=filled[r.geonames_id]) if r.geonames_id in filled else r for r in rows
    ]
