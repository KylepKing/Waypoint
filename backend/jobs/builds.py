"""Batch city builds from the dev portal (decision 12, part 5).

    build_city(job_city_id)     one city of a build job, on the `builds` queue

The builder service runs these, several at once (`--concurrency`), so a job's cities, and
separate jobs, build in parallel. Each city goes through the same steps as scripts/add_city.sh,
writing a build_events row as each stage starts and finishes (the portal's live progress), and
everything lands straight in the database: no PR, no script.

    curated     entry (written from the world catalog if missing), download, places, aspects,
                descriptions, embeddings, walking graph, summary
    on_demand   build (backend.pipeline.on_demand, from OpenStreetMap's servers), summary

The loaders run as subprocesses (`python -m backend.pipeline.<step>`), as the script runs them: each
step's memory is freed when it ends, and one city's failure can't take the others down. Shared
downloads (a region's extract, the Wikivoyage dump) are fetched once under an advisory lock, so two
cities in one region don't download it twice.

Walking graphs are built by the router service (docker/router), which this service asks and then
waits on: a region's graph is built once and serves every city in it. A graph that fails to build
doesn't fail the city; its walking times are then estimated.
"""

import asyncio
import logging
import re
import subprocess
import sys
import time as clock
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg

from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.jobs.app import BUILD_CITY, BUILDS_QUEUE, app
from backend.pipeline import cities
from backend.pipeline.ingest_osm import RAW_DATA
from backend.pipeline.matrix import forget_service_graphs, router_url

logger = logging.getLogger(__name__)

STEP_TIMEOUT_SECONDS = 2 * 3600
DUMP = "enwikivoyage-latest-pages-articles.xml.bz2"
DUMP_URL = f"https://dumps.wikimedia.org/enwikivoyage/latest/{DUMP}"

Connect = Callable[[], AbstractContextManager[psycopg.Connection[Any]]]


class StepFailed(RuntimeError):
    pass


def run_module(args: list[str]) -> list[str]:
    """`python -m <args>`: its output lines, or StepFailed with the last of them."""
    done = subprocess.run(
        [sys.executable, "-m", *args],
        capture_output=True,
        text=True,
        timeout=STEP_TIMEOUT_SECONDS,
        check=False,
    )
    lines = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]
    if done.returncode != 0:
        raise StepFailed("\n".join(lines[-12:]) or f"{args[0]} exited {done.returncode}")
    return lines


def fetch(url: str, path: Path) -> date | None:
    """Download `url` to `path` unless it's there; upstream's build date if it was downloaded."""
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    for candidate in [url, *dated_extracts(url)]:
        with httpx.stream("GET", candidate, follow_redirects=True, timeout=120) as response:
            if response.status_code == 404 and (candidate != url or dated_extracts(url)):
                continue  # Geofabrik's "latest" can point at a day not yet published
            response.raise_for_status()
            modified = response.headers.get("last-modified")
            with part.open("wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    out.write(chunk)
            url = candidate
            break
    else:
        raise StepFailed(f"no download for {url}, nor a dated copy from the past week")
    part.replace(path)
    built = parsedate_to_datetime(modified).date() if modified else None
    with (RAW_DATA / "SNAPSHOT.md").open("a", encoding="utf-8") as log:  # as add_city.sh logs it
        log.write(f"| `{path.name}` | {url} | {path.stat().st_size} | {built or 'unknown'} | |\n")
    return built


DATED_DAYS = 7


def dated_extracts(url: str, today: date | None = None) -> list[str]:
    """For Geofabrik's `<region>-latest.osm.pbf`, its dated copies (`<region>-YYMMDD.osm.pbf`)
    from the past week, newest first: "latest" sometimes redirects to a day not yet published."""
    if "geofabrik.de" not in url or not url.endswith("-latest.osm.pbf"):
        return []
    day = today or datetime.now(UTC).date()
    stem = url.removesuffix("-latest.osm.pbf")
    return [f"{stem}-{(day - timedelta(days=n)):%y%m%d}.osm.pbf" for n in range(1, DATED_DAYS + 1)]


def define_from_catalog(conn: psycopg.Connection[Any], geonames_id: int) -> str:
    """Write the city's entry from the world catalog (city_sources.define); its slug."""
    from backend.pipeline.city_sources import define
    from backend.pipeline.on_demand import user_agent

    row = conn.execute(
        "SELECT geonames_id, name, region, country, population, lat, lon, timezone, admin1"
        " FROM city_catalog WHERE geonames_id = %s",
        (geonames_id,),
    ).fetchone()
    if row is None:
        raise StepFailed(f"GeoNames city {geonames_id} isn't in the catalog")
    with httpx.Client(timeout=30, headers={"User-Agent": user_agent()}) as client:
        entry: cities.CityDefinition = define(conn, client, tuple(row))
        return entry.slug


@dataclass(frozen=True)
class Builder:
    """What a build runs with. Tests swap in fake steps."""

    connect: Connect  # autocommit, so the portal sees every stage at once
    run: Callable[[list[str]], list[str]] = run_module
    fetch: Callable[[str, Path], date | None] = fetch
    define: Callable[[psycopg.Connection[Any], int], str] = define_from_catalog
    # Build a walking graph through the router service, reporting progress; StepFailed if it fails.
    walking_graph: Callable[[str, Callable[[str], None]], None] = lambda graph, report: (
        request_graph(graph, report)
    )
    raw: Path = RAW_DATA


class Progress:
    """Writes a city's stages as they happen."""

    def __init__(self, conn: psycopg.Connection[Any], job_city_id: uuid.UUID) -> None:
        self.conn, self.id, self.stage = conn, job_city_id, "start"

    def __call__(self, stage: str, detail: str) -> None:
        self.stage = stage
        self.conn.execute(
            "INSERT INTO build_events (job_city_id, stage, detail) VALUES (%s, %s, %s)",
            (self.id, stage, detail[:2000]),
        )
        self.conn.execute("UPDATE build_job_cities SET stage = %s WHERE id = %s", (stage, self.id))


def build(builder: Builder, job_city_id: uuid.UUID) -> None:
    """Build one city of a job, recording each stage; a failure marks only this city failed."""
    with builder.connect() as conn:
        row = conn.execute(
            "SELECT c.geonames_id, c.name, c.country, j.mode, j.llm_descriptions, k.region"
            " FROM build_job_cities c JOIN build_jobs j ON j.id = c.job_id"
            " LEFT JOIN city_catalog k ON k.geonames_id = c.geonames_id WHERE c.id = %s",
            (job_city_id,),
        ).fetchone()
        if row is None:
            return  # the job was deleted
        geonames_id, name, country, mode, llm, region = row
        conn.execute(
            "UPDATE build_job_cities SET status = 'running', started_at = now(), error = NULL,"
            " finished_at = NULL WHERE id = %s",
            (job_city_id,),
        )
        progress = Progress(conn, job_city_id)
        try:
            if mode == "curated":
                slug = _curated(builder, conn, progress, job_city_id, geonames_id, llm)
            else:
                place = ", ".join(p for p in (name, region, country) if p)
                slug = _on_demand(builder, conn, progress, job_city_id, place)
            counts, sentence = city_summary(conn, slug)
            progress("summary", sentence)
            conn.execute(
                "UPDATE build_job_cities SET status = 'done', finished_at = now(),"
                " summary = %s WHERE id = %s",
                (psycopg.types.json.Jsonb(counts), job_city_id),
            )
        except Exception as exc:
            logger.exception("build of %s failed at %s", name, progress.stage)
            message = str(exc) or type(exc).__name__
            progress("failed", f"{progress.stage}: {message}")
            conn.execute(
                "UPDATE build_job_cities SET status = 'failed', finished_at = now(), error = %s"
                " WHERE id = %s",
                (message[:4000], job_city_id),
            )


def _curated(
    builder: Builder,
    conn: psycopg.Connection[Any],
    progress: Progress,
    job_city_id: uuid.UUID,
    geonames_id: int,
    llm: bool,
) -> str:
    progress("entry", "finding the extract, boundary and Wikivoyage article")
    found = conn.execute(
        "SELECT slug FROM city_sources WHERE geonames_id = %s", (geonames_id,)
    ).fetchone()
    slug = found[0] if found else builder.define(conn, geonames_id)
    conn.execute("UPDATE build_job_cities SET slug = %s WHERE id = %s", (slug, job_city_id))
    entry = cities.city_definition(slug, conn)
    if not entry.extract or not entry.extract_url:
        raise StepFailed(f"{slug}'s entry has no extract to download")
    boundary = f"relation {entry.boundary_osm_id}" if entry.boundary_osm_id else "matched by name"
    progress("entry", f"{slug}: {entry.extract}, boundary {boundary}")

    progress("download", f"{entry.extract} (shared by every city in the region)")
    extract = builder.raw / entry.extract
    with _lock(builder, f"download:{entry.extract}"):
        built = builder.fetch(entry.extract_url, extract)
    with _lock(builder, f"download:{DUMP}"):
        builder.fetch(DUMP_URL, builder.raw / DUMP)
    snapshot = built or datetime.fromtimestamp(extract.stat().st_mtime, UTC).date()
    progress("download", f"have {entry.extract}, snapshot {snapshot}")

    no_llm = [] if llm else ["--no-llm"]
    steps = [
        ("places", ["backend.pipeline.ingest_osm", slug, "--snapshot-date", snapshot.isoformat()]),
        ("aspects", ["backend.pipeline.aspects", slug]),
        ("descriptions", ["backend.pipeline.ingest_wikivoyage", slug, *no_llm]),
        ("embeddings", ["backend.pipeline.embed", slug]),
    ]  # fmt: skip
    for stage, args in steps:
        progress(stage, "running")
        lines = builder.run(args)
        progress(stage, lines[-1] if lines else "done")

    graph = entry.routing_graph
    if graph and router_url(graph):
        progress("walking graph", f"uses the {graph} router")
    elif graph and get_settings().router_service_url:
        progress("walking graph", f"building {graph} (shared by every city in the region)")
        try:
            builder.walking_graph(graph, lambda detail: progress("walking graph", detail))
            progress("walking graph", f"ready: real walking times from the {graph} router")
        except (StepFailed, httpx.HTTPError) as exc:
            progress("walking graph", f"failed, walking times estimated: {exc}")
    else:
        progress("walking graph", "skipped: no router service, walking times estimated")
    return slug


GRAPH_POLL_SECONDS = 10
GRAPH_TIMEOUT_SECONDS = 4 * 3600


def request_graph(graph: str, report: Callable[[str], None]) -> None:
    """Ask the router service to build the graph (it builds each once), then wait until it
    serves it, reporting each new step."""
    service = (get_settings().router_service_url or "").rstrip("/")
    with httpx.Client(base_url=service, timeout=30) as client:
        client.post(f"/graphs/{graph}").raise_for_status()
        deadline = clock.monotonic() + GRAPH_TIMEOUT_SECONDS
        said = ""
        while clock.monotonic() < deadline:
            g = client.get(f"/graphs/{graph}").json()
            if g.get("status") == "ready":
                forget_service_graphs()
                return
            if g.get("status") == "failed":
                raise StepFailed(str(g.get("detail")))
            if g.get("detail") and g["detail"] != said:
                said = g["detail"]
                report(said)
            clock.sleep(GRAPH_POLL_SECONDS)
    raise StepFailed(f"{graph} took longer than {GRAPH_TIMEOUT_SECONDS // 3600} hours")


BUILDING = re.compile(r"\bbuilding .+ as (\S+)$")


def _on_demand(
    builder: Builder,
    conn: psycopg.Connection[Any],
    progress: Progress,
    job_city_id: uuid.UUID,
    place: str,
) -> str:
    progress("build", f"{place} from OpenStreetMap")
    lines = builder.run(["backend.pipeline.on_demand", place])
    slug = next((m[1] for line in lines if (m := BUILDING.search(line))), None)
    if slug is None:
        raise StepFailed("the build didn't say which city it built")
    conn.execute("UPDATE build_job_cities SET slug = %s WHERE id = %s", (slug, job_city_id))
    progress("build", lines[-1] if lines else "done")
    return slug


def city_summary(conn: psycopg.Connection[Any], slug: str) -> tuple[dict[str, Any], str]:
    row = conn.execute(
        """
        SELECT c.routing_graph, count(p.id),
               count(p.id) FILTER (WHERE EXISTS (SELECT 1 FROM opening_hours h
                                                 WHERE h.place_id = p.id)),
               count(p.id) FILTER (WHERE p.description_source = 'wikivoyage'),
               count(p.id) FILTER (WHERE p.embedding IS NOT NULL)
        FROM cities c LEFT JOIN places p ON p.city_id = c.id
        WHERE c.slug = %s GROUP BY c.id
        """,
        (slug,),
    ).fetchone()
    if row is None:
        raise StepFailed(f"{slug} isn't in the database after its build")
    graph, places, hours, wikivoyage, embedded = row
    counts = {
        "slug": slug,
        "places": places,
        "with_hours": hours,
        "with_wikivoyage": wikivoyage,
        "embedded": embedded,
        "walking_routes": bool(graph and router_url(graph)),
    }
    share = f" ({100 * hours / places:.0f}%)" if places else ""
    return counts, (
        f"{places} places, {hours} with opening hours{share}, {wikivoyage} with Wikivoyage"
        f" descriptions, {embedded} embedded"
    )


@contextmanager
def _lock(builder: Builder, key: str) -> Iterator[None]:
    """One holder at a time across the builder's processes; released when the connection closes."""
    with builder.connect() as conn:
        conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (key,))
        yield


def _connect() -> AbstractContextManager[psycopg.Connection[Any]]:
    return psycopg.connect(sync_database_url(), autocommit=True)


@app.task(name=BUILD_CITY, queue=BUILDS_QUEUE)
async def build_city(job_city_id: str) -> None:
    await asyncio.to_thread(build, Builder(connect=_connect), uuid.UUID(job_city_id))
