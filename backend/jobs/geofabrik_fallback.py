"""Building a city from a Geofabrik extract when OpenStreetMap's public Overpass servers are down.

On-demand builds (decision 8) fetch a city from the public Overpass servers, which volunteers run
and which all go down at times. When they fail, the trip asks the builder service for the
portal's curated build of that city instead (backend/jobs/builds.py): the region's Geofabrik
extract is downloaded (once, and kept), and the city is loaded from it. The builder has the
writable data folder the trip workers don't, and the curated pipeline is already proven there.

The trip waits only until the city's places are loaded and embedded (the build reaches its
walking-graph stage), not for the graph itself. If even that takes longer than the trip can wait,
the build carries on in the background and the next trip there finds the city loaded.
"""

import logging
import math
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

import psycopg
from procrastinate import App, SyncPsycopgConnector

from backend.db.session import sync_database_url
from backend.jobs.app import BUILD_CITY, BUILDS_QUEUE
from backend.pipeline.on_demand import Located

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
MATCH_KM = 25.0  # a catalogue city this close to the geocoded place, with its name, is the one
# Once a build reaches these stages its places are loaded and embedded: a trip can plan there.
USABLE_STAGES = ("walking graph", "summary")

Connect = Callable[[], AbstractContextManager[psycopg.Connection[Any]]]
Defer = Callable[[str], object]


def fallback_builder(
    connect: Connect, defer: Defer | None = None, poll_seconds: float = POLL_SECONDS
) -> Callable[[Located, float | None], str | None]:
    """A function from a geocoded city and a deadline (time.monotonic) to the slug of the city,
    built from Geofabrik by the builder, or None if it isn't in the catalogue, the build failed,
    or the deadline passed first."""
    send = defer or _defer

    def build(place: Located, deadline: float | None) -> str | None:
        with connect() as conn:
            geonames_id = catalogue_city(conn, place)
            if geonames_id is None:
                logger.info("%s isn't in the catalogue: no Geofabrik build", place.display_name)
                return None
            job_city = _queued_build(conn, geonames_id)
            if job_city is None:
                job_city = _new_build(conn, geonames_id)
                conn.commit()
                send(job_city)
            while True:
                row = conn.execute(
                    "SELECT status, stage, slug FROM build_job_cities WHERE id = %s",
                    (job_city,),
                ).fetchone()
                conn.commit()  # a fresh snapshot each time
                if row is None:
                    return None
                status, stage, slug = row
                if status == "done" or (status == "running" and stage in USABLE_STAGES):
                    return str(slug) if slug else None
                if status == "failed":
                    return None
                if deadline is not None and time.monotonic() + poll_seconds > deadline:
                    logger.info("Geofabrik build of %s still running", place.display_name)
                    return None
                time.sleep(poll_seconds)

    return build


def catalogue_city(conn: psycopg.Connection[Any], place: Located) -> int | None:
    """The catalogue city the geocoder found: the same name and country within MATCH_KM, most
    populous first; else the nearest city of that country within MATCH_KM."""
    rows = conn.execute(
        "SELECT geonames_id, name, ascii_name, lat, lon, population FROM city_catalog"
        " WHERE country = %s AND lat BETWEEN %s AND %s AND lon BETWEEN %s AND %s",
        (
            place.country,
            place.lat - 0.5,
            place.lat + 0.5,
            place.lon - 0.7,
            place.lon + 0.7,
        ),
    ).fetchall()
    near = [(r, _km(place.lat, place.lon, r[3], r[4])) for r in rows]
    near = [(r, km) for r, km in near if km <= MATCH_KM]
    if not near:
        return None
    wanted = place.name.casefold()
    named = [(r, km) for r, km in near if wanted in (str(r[1]).casefold(), str(r[2]).casefold())]
    if named:
        return int(max(named, key=lambda rk: rk[0][5])[0][0])
    return int(min(near, key=lambda rk: rk[1])[0][0])


def _queued_build(conn: psycopg.Connection[Any], geonames_id: int) -> Any:
    """A build of this city already queued or running (another trip's, or the portal's)."""
    row = conn.execute(
        "SELECT id FROM build_job_cities WHERE geonames_id = %s"
        " AND status IN ('queued', 'running') ORDER BY started_at NULLS LAST LIMIT 1",
        (geonames_id,),
    ).fetchone()
    return None if row is None else row[0]


def _new_build(conn: psycopg.Connection[Any], geonames_id: int) -> Any:
    """A curated build job of one city, with Wikivoyage text as written (no model calls)."""
    job = conn.execute(
        "INSERT INTO build_jobs (mode, llm_descriptions) VALUES ('curated', false) RETURNING id"
    ).fetchone()
    assert job is not None
    row = conn.execute(
        "INSERT INTO build_job_cities (job_id, geonames_id, name, country)"
        " SELECT %s, geonames_id, name, country FROM city_catalog WHERE geonames_id = %s"
        " RETURNING id",
        (job[0], geonames_id),
    ).fetchone()
    assert row is not None
    return row[0]


def _defer(job_city_id: str) -> None:
    """Queue the build for the builder service, from a worker thread (synchronously)."""
    app = App(connector=SyncPsycopgConnector(conninfo=sync_database_url()))
    with app.open():
        app.configure_task(BUILD_CITY, queue=BUILDS_QUEUE).defer(job_city_id=str(job_city_id))


def _km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(h))
