"""Finding the city a trip is for, building it first if Waypoint doesn't have it (decision 8).

    OnDemandCities.resolve(name, deadline_seconds) -> Found | Ambiguous | NotFound | Failed

1. Geocode the traveler's own words (Nominatim), so "Lisboa", "Lisbon" and "Lisbonne" all land on
   the same OSM object.
2. Two or more settlements of similar standing in different places ("Springfield"): ask which one,
   rather than guess.
3. A city already loaded with that OSM object, or whose area contains the place (a neighbourhood,
   or a curated city recorded under a slightly different boundary), is used as it is.
4. Otherwise build it (backend/pipeline/on_demand.py) and commit, so the next trip there is fast.

A build failure (OSM services down) is `Failed`: the harness then falls back to basic mode, the
ladder's last rung, as decision 8 says. With a `fallback` (the worker's), a build that fails
because the public Overpass servers are down is tried once more from the region's Geofabrik
extract, by the builder service (backend/jobs/geofabrik_fallback.py), before giving up.
"""

import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx
import psycopg

from backend.names import normalize_name
from backend.pipeline.on_demand import (
    BuildFailed,
    Encode,
    Located,
    TimezoneAt,
    build_city,
    geocode,
)

logger = logging.getLogger(__name__)

# A second result at least this important relative to the first, and this far away, is a real
# alternative worth asking about (Nominatim's importance runs 0..1, mostly from Wikipedia links).
AMBIGUOUS_IMPORTANCE = 0.75
AMBIGUOUS_DISTANCE_KM = 50
NETWORK_SHARE = 0.7  # of a build's time, for Overpass


@dataclass(frozen=True)
class Found:
    slug: str
    built: bool  # True when this request built it
    counts: dict[str, int]
    source: str = "OpenStreetMap"  # where a built city came from: Overpass, or a Geofabrik extract


@dataclass(frozen=True)
class Ambiguous:
    question: str


@dataclass(frozen=True)
class NotFound:
    question: str


@dataclass(frozen=True)
class Failed:
    reason: str


Resolved = Found | Ambiguous | NotFound | Failed


@dataclass
class OnDemandCities:
    conn: psycopg.Connection[Any]
    client: httpx.Client
    encode: Encode
    model_name: str
    timezone_at: TimezoneAt
    today: date
    # Builds the city from a Geofabrik extract when Overpass fails: (place, deadline) -> slug or
    # None. None: no fallback (tests, the command line).
    fallback: Callable[[Located, float | None], str | None] | None = None

    def resolve(
        self,
        name: str,
        *,
        country: str | None = None,
        region: str | None = None,
        deadline_seconds: float | None = None,
    ) -> Resolved:
        """`country` (ISO code) and `region` narrow it down when the traveler gave them."""
        try:
            found = geocode(f"{name}, {region}" if region else name, self.client, country=country)
            if not found and (region or country):  # a wrong or unusual region: the name alone
                found = geocode(name, self.client)
        except BuildFailed as exc:
            return Failed(f"couldn't look up {name!r}: {exc}")
        if not found:
            return NotFound(
                f"I couldn't find a city called {name!r}. Which city, and in which country?"
            )
        best = found[0]
        rivals = [r for r in found[1:] if _rival(best, r)]
        if rivals:
            options = " or ".join(r.display_name for r in [best, *rivals[:2]])
            return Ambiguous(f"Which {best.name} do you mean: {options}?")

        existing = self._existing(best)
        if existing is not None:
            return Found(existing, built=False, counts={})
        # The network gets most of the time; the rest is for loading and embedding the places.
        deadline = (
            None
            if deadline_seconds is None
            else time.monotonic() + NETWORK_SHARE * deadline_seconds
        )
        try:
            counts = build_city(
                self.conn,
                best,
                snapshot=self.today,
                client=self.client,
                encode=self.encode,
                model_name=self.model_name,
                timezone_at=self.timezone_at,
                deadline=deadline,
            )
        except BuildFailed as exc:
            self.conn.rollback()
            if self.fallback is not None:
                logger.info("Overpass build of %s failed (%s): trying Geofabrik", best.name, exc)
                full = None if deadline_seconds is None else time.monotonic() + deadline_seconds
                slug = self.fallback(best, full)
                if slug is not None:
                    return Found(slug, built=True, counts={}, source="a Geofabrik extract")
                return Failed(
                    f"couldn't build {best.display_name}: {exc}; the Geofabrik build didn't"
                    " finish in time (it carries on, so the next trip there finds it)"
                )
            return Failed(f"couldn't build {best.display_name}: {exc}")
        except Exception:
            self.conn.rollback()
            raise
        self.conn.commit()
        return Found(best.slug, built=True, counts=counts)

    def _existing(self, located: Located) -> str | None:
        """A loaded city that is this place: the same OSM object, else one whose area holds it."""
        row = self.conn.execute(
            "SELECT slug FROM cities WHERE osm_ref = %(ref)s"
            " UNION ALL"
            " (SELECT slug FROM cities WHERE country = %(country)s"
            "  AND ST_Covers(bbox, ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography)"
            "  ORDER BY ST_Area(bbox) LIMIT 1)"
            " LIMIT 1",
            {
                "ref": located.osm_ref,
                "country": located.country,
                "lon": located.lon,
                "lat": located.lat,
            },
        ).fetchone()
        return None if row is None else str(row[0])


def _rival(best: Located, other: Located) -> bool:
    """Another settlement of similar standing, somewhere else, that the traveler may have meant."""
    if other.osm_ref == best.osm_ref or best.importance <= 0:
        return False
    if normalize_name(other.name) != normalize_name(best.name):
        return False  # a different place that happens to match ("Cancun" also finds Changchun)
    close_in_standing = other.importance >= AMBIGUOUS_IMPORTANCE * best.importance
    return close_in_standing and _km(best, other) >= AMBIGUOUS_DISTANCE_KM


def _km(a: Located, b: Located) -> float:
    """Great-circle distance."""
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(h))
