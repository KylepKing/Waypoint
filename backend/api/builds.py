"""Build jobs from the dev portal (decision 12, part 5), admins only.

POST /admin/builds                  queue a job: up to 10 catalog cities, curated or on-demand,
                                    descriptions rewritten by the model or not (off by default)
GET  /admin/builds                  recent jobs, each city's status and stage
GET  /admin/builds/{id}             one job, with every stage each city has reached (the portal
                                    polls this for live progress)
GET  /admin/builds/estimate?cities=&llm_descriptions=
                                    projected cost, time and disk for both modes
POST /admin/builds/cities/{id}/retry
                                    build a failed city again

Each city is its own job on the `builds` queue (backend/jobs/builds.py), deferred by name. A city
whose builder stopped mid-build (a restart, a crash) would show as running forever, and block
building it again: reading the jobs marks such a city failed, so it can be retried.

"""

import math
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import SignedIn, _audit, check_csrf, require_admin
from backend.config import get_settings
from backend.db.session import get_session
from backend.jobs.app import BUILD_CITY, BUILDS_QUEUE
from backend.jobs.app import defer_app as jobs

router = APIRouter(prefix="/admin/builds")
Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[SignedIn, Depends(require_admin)]

MAX_CITIES = 10
Mode = Literal["curated", "on_demand"]

# Projections, from the builds so far: New Orleans's model-written descriptions cost $0.12, and the
# loaders take about 5 minutes a city plus the download. On-demand builds use no model at all.
DESCRIPTIONS_USD = (0.08, 0.20)
MINUTES = {"curated": (6, 15), "on_demand": (3, 8)}
EXTRACT_GB = (0.1, 1.5)  # a region's extract, downloaded once and shared by its cities
DATABASE_MB = {"curated": (20, 80), "on_demand": (5, 40)}


class NewJob(BaseModel):
    geonames_ids: list[int] = Field(min_length=1, max_length=MAX_CITIES)
    mode: Mode = "curated"
    llm_descriptions: bool = False


class JobCity(BaseModel):
    id: uuid.UUID
    geonames_id: int
    name: str
    country: str
    slug: str | None
    status: Literal["queued", "running", "done", "failed"]
    stage: str | None
    error: str | None
    summary: dict[str, Any]
    started_at: datetime | None
    finished_at: datetime | None


class Event(BaseModel):
    job_city_id: uuid.UUID
    at: datetime
    stage: str
    detail: str


class Job(BaseModel):
    id: uuid.UUID
    created_at: datetime
    created_by: str | None  # email
    mode: Mode
    llm_descriptions: bool
    cities: list[JobCity]
    events: list[Event] = []


INTERRUPTED = "interrupted: the builder stopped during this build. Retry it"
# A city is still building while its job waits in the queue or is held by a worker whose heartbeat
# is fresh. Cities of a job queued in the last minute are left alone: they're written before their
# queue jobs are.
_RECOVER = """
    WITH stranded AS (
        UPDATE build_job_cities c SET status = 'failed', finished_at = now(), error = :error
        FROM build_jobs j
        WHERE j.id = c.job_id AND c.status IN ('queued', 'running')
          AND j.created_at < now() - interval '1 minute'
          AND NOT EXISTS (
              SELECT 1 FROM procrastinate_jobs q
              LEFT JOIN procrastinate_workers w ON w.id = q.worker_id
              WHERE q.args->>'job_city_id' = c.id::text AND (q.status = 'todo'
                  OR (q.status = 'doing' AND w.last_heartbeat > now() - interval '2 minutes'))
          )
        RETURNING c.id, c.stage
    )
    INSERT INTO build_events (job_city_id, stage, detail)
    SELECT id, 'failed', coalesce(stage, 'queued') || ': ' || :error FROM stranded
"""


async def recover_stranded(session: AsyncSession) -> None:
    """Mark cities whose builder stopped mid-build as failed (see the module docstring)."""
    await session.execute(text(_RECOVER), {"error": INTERRUPTED})
    await session.commit()


class Projection(BaseModel):
    cost_usd: tuple[float, float]
    minutes: tuple[int, int]  # wall clock, with BUILD_CONCURRENCY cities at once
    disk_gb: tuple[float, float]
    notes: list[str]


class Estimate(BaseModel):
    cities: int
    concurrency: int
    curated: Projection
    on_demand: Projection


@router.get("/estimate")
async def estimate(_: Admin, cities: int = 1, llm_descriptions: bool = False) -> Estimate:
    """What a job of this many cities would take, either way."""
    n = max(1, min(cities, MAX_CITIES))
    concurrency = get_settings().build_concurrency
    rounds = math.ceil(n / concurrency)

    def projection(mode: Mode) -> Projection:
        low, high = MINUTES[mode]
        db_low, db_high = (n * mb / 1000 for mb in DATABASE_MB[mode])
        notes = []
        cost = (0.0, 0.0)
        if mode == "curated":
            if llm_descriptions:
                cost = (n * DESCRIPTIONS_USD[0], n * DESCRIPTIONS_USD[1])
                notes.append("the model rewrites Wikivoyage descriptions")
            else:
                notes.append("descriptions as Wikivoyage wrote them: free")
            notes.append("each new region's extract is downloaded once, then reused")
            notes.append("real walking times where a router serves the region, else estimated")
            disk = (db_low, n * EXTRACT_GB[1] + db_high)
        else:
            notes.append("built from OpenStreetMap's public servers; no model, no downloads")
            notes.append("walking times estimated from distance")
            disk = (db_low, db_high)
        return Projection(
            cost_usd=(round(cost[0], 2), round(cost[1], 2)),
            minutes=(low * rounds, high * rounds),
            disk_gb=(round(disk[0], 2), round(disk[1], 2)),
            notes=notes,
        )

    return Estimate(
        cities=n,
        concurrency=concurrency,
        curated=projection("curated"),
        on_demand=projection("on_demand"),
    )


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(check_csrf)])
async def queue_job(body: NewJob, admin: Admin, session: Session) -> Job:
    """Queue a job: every city starts building as soon as the builder has room."""
    await recover_stranded(session)
    ids = list(dict.fromkeys(body.geonames_ids))
    rows = (
        await session.execute(
            text(
                "SELECT k.geonames_id, k.name, k.country,"
                " EXISTS (SELECT 1 FROM cities c LEFT JOIN city_sources s ON s.slug = c.slug"
                "   WHERE s.geonames_id = k.geonames_id"
                "   OR (c.country = k.country AND lower(c.name) = lower(k.name))) AS loaded,"
                " EXISTS (SELECT 1 FROM build_job_cities b WHERE b.geonames_id = k.geonames_id"
                "   AND b.status IN ('queued', 'running')) AS building"
                " FROM city_catalog k WHERE k.geonames_id = ANY(:ids)"
            ),
            {"ids": ids},
        )
    ).all()
    found = {r.geonames_id: r for r in rows}
    problems = [f"{i} isn't in the catalog" for i in ids if i not in found]
    problems += [f"{r.name} is already loaded" for r in rows if r.loaded]
    problems += [f"{r.name} is already building" for r in rows if r.building]
    if problems:
        raise HTTPException(status.HTTP_409_CONFLICT, "; ".join(problems))

    job_id = (
        await session.execute(
            text(
                "INSERT INTO build_jobs (created_by, mode, llm_descriptions)"
                " VALUES (:user, :mode, :llm) RETURNING id"
            ),
            {"user": admin.user_id, "mode": body.mode, "llm": body.llm_descriptions},
        )
    ).scalar_one()
    city_ids = []
    for i in ids:
        city_ids.append(
            (
                await session.execute(
                    text(
                        "INSERT INTO build_job_cities (job_id, geonames_id, name, country)"
                        " VALUES (:job, :g, :name, :country) RETURNING id"
                    ),
                    {"job": job_id, "g": i, "name": found[i].name, "country": found[i].country},
                )
            ).scalar_one()
        )
    await _audit(
        session,
        admin.user_id,
        "build_job_queued",
        {
            "job": str(job_id),
            "mode": body.mode,
            "llm_descriptions": body.llm_descriptions,
            "cities": [found[i].name for i in ids],
        },
    )
    await session.commit()
    task = jobs.configure_task(BUILD_CITY, queue=BUILDS_QUEUE)
    for city_id in city_ids:
        await task.defer_async(job_city_id=str(city_id))
    return await _job(session, job_id, with_events=False)


@router.post("/cities/{job_city_id}/retry", dependencies=[Depends(check_csrf)])
async def retry_city(job_city_id: uuid.UUID, admin: Admin, session: Session) -> Job:
    """Build a failed city again, in its job, with the job's options."""
    row = (
        await session.execute(
            text(
                "SELECT b.job_id, b.name, EXISTS (SELECT 1 FROM cities c"
                "   LEFT JOIN city_sources s ON s.slug = c.slug"
                "   WHERE s.geonames_id = b.geonames_id"
                "   OR (c.country = b.country AND lower(c.name) = lower(b.name))) AS loaded"
                " FROM build_job_cities b WHERE b.id = :id"
            ),
            {"id": job_city_id},
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such city in a build job")
    if row.loaded:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{row.name} is already loaded")
    # Only from failed, so a double click queues one build.
    reset = await session.execute(
        text(
            "UPDATE build_job_cities SET status = 'queued', stage = NULL, error = NULL,"
            " started_at = NULL, finished_at = NULL WHERE id = :id AND status = 'failed'"
        ),
        {"id": job_city_id},
    )
    if reset.rowcount != 1:  # type: ignore[attr-defined]
        raise HTTPException(status.HTTP_409_CONFLICT, f"{row.name} isn't failed")
    await _audit(
        session, admin.user_id, "build_city_retried", {"job": str(row.job_id), "city": row.name}
    )
    await session.commit()
    task = jobs.configure_task(BUILD_CITY, queue=BUILDS_QUEUE)
    await task.defer_async(job_city_id=str(job_city_id))
    return await _job(session, row.job_id, with_events=False)


@router.get("")
async def list_jobs(_: Admin, session: Session, limit: int = 20) -> list[Job]:
    await recover_stranded(session)
    ids = (
        await session.execute(
            text("SELECT id FROM build_jobs ORDER BY created_at DESC LIMIT :n"),
            {"n": max(1, min(limit, 100))},
        )
    ).scalars()
    return [await _job(session, i, with_events=False) for i in ids]


@router.get("/{job_id}")
async def get_job(job_id: uuid.UUID, _: Admin, session: Session) -> Job:
    await recover_stranded(session)
    return await _job(session, job_id, with_events=True)


async def _job(session: AsyncSession, job_id: uuid.UUID, *, with_events: bool) -> Job:
    head = (
        await session.execute(
            text(
                "SELECT j.id, j.created_at, u.email AS created_by, j.mode, j.llm_descriptions"
                " FROM build_jobs j LEFT JOIN users u ON u.id = j.created_by WHERE j.id = :id"
            ),
            {"id": job_id},
        )
    ).first()
    if head is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such job")
    cities = (
        await session.execute(
            text(
                "SELECT id, geonames_id, name, country, slug, status, stage, error, summary,"
                " started_at, finished_at FROM build_job_cities WHERE job_id = :id ORDER BY name"
            ),
            {"id": job_id},
        )
    ).all()
    events: Sequence[Any] = []
    if with_events:
        events = (
            await session.execute(
                text(
                    "SELECT e.job_city_id, e.at, e.stage, e.detail FROM build_events e"
                    " JOIN build_job_cities c ON c.id = e.job_city_id"
                    " WHERE c.job_id = :id ORDER BY e.id"
                ),
                {"id": job_id},
            )
        ).all()
    return Job(
        **head._mapping,
        cities=[JobCity.model_validate(c._mapping) for c in cities],
        events=[Event.model_validate(e._mapping) for e in events],
    )
