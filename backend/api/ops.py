"""The dev portal's operations pages (decision 12, part 6), admins only.

GET /admin/health                  the database, the job queues and their workers, the walking
                                   routers, and the public map servers on-demand builds use
GET /admin/trips?limit=            recent trips: request, city, outcome, mode, fallbacks, cost, time
GET /admin/trips/{id}              one trip's stages and model calls, to debug a bad plan
GET /admin/evals                   evaluation runs (eval/results/*/summary.json), newest first
GET /admin/evals/{run}/report      a run's report.html
GET /admin/disk                    downloaded extracts, walking graphs, the database, free space

Health checks run at most every 30 seconds and side by side, so a dead service costs one timeout.
The circuit breakers live inside each worker process, so they aren't shown here.
"""

import asyncio
import json
import shutil
import time as clock
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import SignedIn, require_admin
from backend.config import get_settings
from backend.db.session import get_session

router = APIRouter(prefix="/admin")
Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[SignedIn, Depends(require_admin)]

HEALTH_SECONDS = 30
CHECK_TIMEOUT = 5.0
# A worker writes a heartbeat every few seconds; one silent this long has stopped, and a job it
# held as "doing" will never finish (procrastinate doesn't retry it on its own).
STALE_HEARTBEAT = "2 minutes"
NOMINATIM_STATUS = "https://nominatim.openstreetmap.org/status"
# overpass-api.de answers 406 to httpx's default User-Agent; the public servers ask for a named one.
HEALTH_AGENT = "Waypoint/0.1 (dev portal health check)"
# Overpass servers are checked with the smallest real query, not their /status page: a server's
# status page can hang while it answers queries (overpass.private.coffee did), and a query is what
# builds need. Ten seconds, as a busy server is slow but still usable.
OVERPASS = "Overpass"
OVERPASS_QUERY = "[out:json][timeout:5];node(1);out;"
OVERPASS_TIMEOUT = 10.0
REPO = Path(__file__).resolve().parents[2]
EVAL_RESULTS = REPO / "eval" / "results"
DATA = REPO / "data"

_health: tuple[float, "Health"] | None = None

State = Literal["ok", "warn", "down"]


class Check(BaseModel):
    name: str
    state: State
    detail: str
    ms: int | None = None


class Queue(BaseModel):
    name: str
    waiting: int
    running: int
    stalled: int  # held by a worker that stopped: never finishes on its own
    oldest_wait_seconds: int | None


class Health(BaseModel):
    checked_at: datetime
    checks: list[Check]
    queues: list[Queue]
    workers_alive: int


@router.get("/health")
async def health(_: Admin, session: Session) -> Health:
    global _health
    if _health is not None and clock.monotonic() - _health[0] < HEALTH_SECONDS:
        return _health[1]
    started = clock.monotonic()
    await session.execute(text("SELECT 1"))
    database = Check(
        name="Database",
        state="ok",
        detail="answers",
        ms=round(1000 * (clock.monotonic() - started)),
    )
    queues, workers = await _queues(session)
    services = _overpass_overall(list(await asyncio.gather(*_service_checks())))
    queue_check = _queue_check(queues, workers)
    result = Health(
        checked_at=datetime.now(UTC),
        checks=[database, queue_check, *services],
        queues=queues,
        workers_alive=workers,
    )
    _health = (clock.monotonic(), result)
    return result


async def _queues(session: AsyncSession) -> tuple[list[Queue], int]:
    rows = (
        await session.execute(
            text(
                f"""
                SELECT j.queue_name AS name,
                       count(*) FILTER (WHERE j.status = 'todo') AS waiting,
                       count(*) FILTER (WHERE j.status = 'doing'
                           AND w.last_heartbeat > now() - interval '{STALE_HEARTBEAT}') AS running,
                       count(*) FILTER (WHERE j.status = 'doing' AND (w.id IS NULL
                           OR w.last_heartbeat <= now() - interval '{STALE_HEARTBEAT}')) AS stalled,
                       extract(epoch FROM now() - min(d.at) FILTER (WHERE j.status = 'todo'))::int
                           AS oldest_wait_seconds
                FROM procrastinate_jobs j
                LEFT JOIN procrastinate_workers w ON w.id = j.worker_id
                LEFT JOIN LATERAL (
                    SELECT min(e.at) AS at FROM procrastinate_events e
                    WHERE e.job_id = j.id AND e.type = 'deferred'
                ) d ON true
                WHERE j.status IN ('todo', 'doing')
                GROUP BY j.queue_name ORDER BY j.queue_name
                """
            )
        )
    ).all()
    found = {r.name: Queue.model_validate(r._mapping) for r in rows}
    for name in ("builds", "trips"):  # always shown, even when idle
        found.setdefault(
            name, Queue(name=name, waiting=0, running=0, stalled=0, oldest_wait_seconds=None)
        )
    workers = await session.scalar(
        text(
            "SELECT count(*) FROM procrastinate_workers"
            f" WHERE last_heartbeat > now() - interval '{STALE_HEARTBEAT}'"
        )
    )
    return sorted(found.values(), key=lambda q: q.name), workers or 0


def _queue_check(queues: list[Queue], workers: int) -> Check:
    stalled = sum(q.stalled for q in queues)
    waiting = sum(q.waiting for q in queues)
    if workers == 0:
        return Check(
            name="Job queue",
            state="down",
            detail=f"no worker is running; {waiting} job{'s' if waiting != 1 else ''} waiting",
        )
    if stalled:
        return Check(
            name="Job queue",
            state="warn",
            detail=f"{stalled} job{'s' if stalled != 1 else ''} held by a worker that stopped",
        )
    return Check(
        name="Job queue", state="ok", detail=f"{workers} worker{'s' if workers != 1 else ''} alive"
    )


def _service_checks() -> list[Any]:
    settings = get_settings()
    checks = []
    if settings.router_service_url:
        checks.append(_router_service(settings.router_service_url))
    if settings.transit_service_url:
        checks.append(_transit_service(settings.transit_service_url))
    checks.append(
        _probe("Walking router", f"{settings.osrm_url}/nearest/v1/foot/0,0", lambda _: "answers")
    )
    for url in settings.overpass_urls:
        host = httpx.URL(url).host
        checks.append(
            _probe(
                f"{OVERPASS} · {host}",
                f"{url}?{urlencode({'data': OVERPASS_QUERY})}",
                _overpass,
                wait=OVERPASS_TIMEOUT,
            )
        )
    checks.append(_probe("Nominatim", NOMINATIM_STATUS, lambda _: "answers"))
    return checks


async def _router_service(base: str) -> Check:
    def describe(response: httpx.Response) -> str:
        graphs: dict[str, dict[str, Any]] = response.json()
        ready = [n for n, g in graphs.items() if g.get("status") == "ready"]
        other = [f"{n} {g.get('status')}" for n, g in graphs.items() if g.get("status") != "ready"]
        return ", ".join([f"{len(ready)} graph{'s' if len(ready) != 1 else ''} ready", *other])

    check = await _probe("Router service", f"{base.rstrip('/')}/graphs", describe)
    if check.state == "ok" and ("failed" in check.detail or check.detail.startswith("0 graphs")):
        check.state = "warn"
    return check


async def _transit_service(base: str) -> Check:
    def describe(response: httpx.Response) -> str:
        networks: dict[str, dict[str, Any]] = response.json()
        by: dict[str, int] = {}
        for n in networks.values():
            by[str(n.get("status"))] = by.get(str(n.get("status")), 0) + 1
        ready = by.pop("ready", 0)
        parts = [f"{ready} {'city' if ready == 1 else 'cities'} with transit"]
        return ", ".join([*parts, *(f"{v} {k.replace('_', ' ')}" for k, v in sorted(by.items()))])

    check = await _probe("Transit service", f"{base.rstrip('/')}/networks", describe)
    if check.state == "ok" and "failed" in check.detail:
        check.state = "warn"
    return check


def _overpass(response: httpx.Response) -> str:
    """A server that answers the tiny query with data is usable; one that answers with an error
    page (busy, overloaded) isn't."""
    if '"elements"' not in response.text:
        raise ValueError("answered without data")
    return "answers a query"


def _overpass_overall(checks: list[Check]) -> list[Check]:
    """On-demand builds try each Overpass server in turn, so one down while another answers is a
    warning, not an outage. Only when none answers are they down."""
    servers = [c for c in checks if c.name.startswith(OVERPASS)]
    if any(c.state == "ok" for c in servers):
        for c in servers:
            if c.state == "down":
                c.state = "warn"
                c.detail = f"{c.detail}; builds use the servers that answer"
    return checks


async def _probe(name: str, url: str, describe: Any, *, wait: float = CHECK_TIMEOUT) -> Check:
    started = clock.monotonic()
    try:
        contact = get_settings().api_contact.strip()
        agent = f"{HEALTH_AGENT[:-1]}; {contact})" if contact else HEALTH_AGENT
        async with httpx.AsyncClient(timeout=wait, headers={"User-Agent": agent}) as client:
            response = await client.get(url)
        ms = round(1000 * (clock.monotonic() - started))
        if response.status_code >= 400:
            return Check(name=name, state="down", detail=f"HTTP {response.status_code}", ms=ms)
        return Check(name=name, state="ok", detail=describe(response), ms=ms)
    except httpx.TimeoutException:
        return Check(name=name, state="down", detail=f"no answer in {wait:.0f} s")
    except ValueError as exc:  # it answered, but not usefully (describe said why)
        return Check(name=name, state="down", detail=str(exc) or "bad answer")
    except httpx.HTTPError as exc:
        return Check(name=name, state="down", detail=type(exc).__name__)


class TripRow(BaseModel):
    id: uuid.UUID
    created_at: datetime
    request: str
    city: str | None
    status: str
    outcome: str | None
    mode: str
    fallbacks: list[str]  # each degraded stage's reason
    cost_usd: float
    seconds: int | None  # first stage to last
    stuck: bool  # queued or running, but its job is no longer held by a live worker


class TripStage(BaseModel):
    at: datetime
    stage: str
    detail: str | None


class TripCall(BaseModel):
    purpose: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    seconds: float


class TripDetail(BaseModel):
    trip: TripRow
    failure_reason: str | None
    question: str | None
    stages: list[TripStage]
    calls: list[TripCall]


_TRIPS = f"""
    SELECT t.id, t.created_at, t.raw_request AS request, c.name AS city, t.status, t.outcome,
           t.mode, coalesce(l.cost, 0) AS cost_usd,
           extract(epoch FROM e.last_at - e.first_at)::int AS seconds,
           coalesce(e.fallbacks, '{{}}') AS fallbacks,
           (t.status IN ('queued', 'running') AND NOT EXISTS (
               SELECT 1 FROM procrastinate_jobs j
               LEFT JOIN procrastinate_workers w ON w.id = j.worker_id
               WHERE j.args->>'trip_id' = t.id::text AND (j.status = 'todo'
                   OR (j.status = 'doing'
                       AND w.last_heartbeat > now() - interval '{STALE_HEARTBEAT}'))
           )) AS stuck
    FROM trips t
    LEFT JOIN cities c ON c.id = t.city_id
    LEFT JOIN (SELECT trip_id, sum(cost_usd) AS cost FROM llm_calls GROUP BY trip_id) l
        ON l.trip_id = t.id
    LEFT JOIN LATERAL (
        SELECT min(created_at) AS first_at, max(created_at) AS last_at,
               array_agg(payload->>'detail' ORDER BY seq)
                   FILTER (WHERE event_type = 'degraded') AS fallbacks
        FROM trip_events WHERE trip_id = t.id
    ) e ON true
"""


@router.get("/trips")
async def recent_trips(_: Admin, session: Session, limit: int = 30) -> list[TripRow]:
    rows = (
        await session.execute(
            text(_TRIPS + " ORDER BY t.created_at DESC LIMIT :n"), {"n": max(1, min(limit, 200))}
        )
    ).all()
    return [TripRow.model_validate(r._mapping) for r in rows]


@router.get("/trips/{trip_id}")
async def trip_detail(trip_id: uuid.UUID, _: Admin, session: Session) -> TripDetail:
    row = (await session.execute(text(_TRIPS + " WHERE t.id = :id"), {"id": trip_id})).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such trip")
    extra = (
        await session.execute(
            text("SELECT failure_reason, question FROM trips WHERE id = :id"), {"id": trip_id}
        )
    ).one()
    stages = (
        await session.execute(
            text(
                "SELECT created_at AS at, event_type AS stage, payload->>'detail' AS detail"
                " FROM trip_events WHERE trip_id = :id ORDER BY seq"
            ),
            {"id": trip_id},
        )
    ).all()
    calls = (
        await session.execute(
            text(
                "SELECT purpose, model, prompt_tokens, completion_tokens, cost_usd, seconds"
                " FROM llm_calls WHERE trip_id = :id ORDER BY id"
            ),
            {"id": trip_id},
        )
    ).all()
    return TripDetail(
        trip=TripRow.model_validate(row._mapping),
        failure_reason=extra.failure_reason,
        question=extra.question,
        stages=[TripStage.model_validate(s._mapping) for s in stages],
        calls=[TripCall.model_validate(c._mapping) for c in calls],
    )


class EvalArm(BaseModel):
    arm: str
    cases: int
    pass_rate: float | None = None
    total_cost_usd: float | None = None
    latency_p50_seconds: float | None = None
    fallback_rate: float | None = None


class EvalRun(BaseModel):
    name: str
    finished_at: datetime
    arms: list[EvalArm]
    has_report: bool


@router.get("/evals")
async def eval_runs(_: Admin) -> list[EvalRun]:
    runs = []
    for summary in EVAL_RESULTS.glob("*/summary.json") if EVAL_RESULTS.is_dir() else []:
        try:
            arms = json.loads(summary.read_text(encoding="utf-8"))
            parsed = [EvalArm.model_validate(a) for a in arms]
        except (ValueError, TypeError):
            continue  # a run still writing, or an older format
        runs.append(
            EvalRun(
                name=summary.parent.name,
                finished_at=datetime.fromtimestamp(summary.stat().st_mtime, UTC),
                arms=parsed,
                has_report=(summary.parent / "report.html").is_file(),
            )
        )
    return sorted(runs, key=lambda r: r.finished_at, reverse=True)


@router.get("/evals/{run}/report", response_class=FileResponse)
async def eval_report(run: str, _: Admin) -> FileResponse:
    # Only a run directory that exists, by its exact name: no path from the request is joined in.
    names = {p.name: p for p in EVAL_RESULTS.iterdir()} if EVAL_RESULTS.is_dir() else {}
    report = names[run] / "report.html" if run in names else None
    if report is None or not report.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no report for that run")
    return FileResponse(report, media_type="text/html")


class DiskItem(BaseModel):
    name: str
    bytes: int


class Disk(BaseModel):
    extracts: list[DiskItem]  # data/raw: downloaded OpenStreetMap extracts and dumps
    graphs: list[DiskItem]  # data/osrm: walking graphs, one per extract
    database_bytes: int
    free_bytes: int | None  # on the disk holding data/
    total_bytes: int | None


@router.get("/disk")
async def disk(_: Admin, session: Session) -> Disk:
    database = await session.scalar(text("SELECT pg_database_size(current_database())"))
    raw, graphs = await asyncio.to_thread(
        lambda: (_sizes(DATA / "raw"), _graph_sizes(DATA / "osrm"))
    )
    usage = shutil.disk_usage(DATA) if DATA.is_dir() else None
    return Disk(
        extracts=raw,
        graphs=graphs,
        database_bytes=database or 0,
        free_bytes=usage.free if usage else None,
        total_bytes=usage.total if usage else None,
    )


def _sizes(folder: Path) -> list[DiskItem]:
    """Each file or subfolder directly in `folder`, largest first."""
    if not folder.is_dir():
        return []
    items = [DiskItem(name=p.name, bytes=_size(p)) for p in folder.iterdir()]
    return sorted(items, key=lambda i: -i.bytes)


def _graph_sizes(folder: Path) -> list[DiskItem]:
    """A graph is many files sharing a stem (louisiana-latest.osrm.*): summed per graph."""
    if not folder.is_dir():
        return []
    totals: dict[str, int] = {}
    for p in folder.iterdir():
        stem = p.name.split(".osrm")[0] if ".osrm" in p.name else p.name
        totals[stem] = totals.get(stem, 0) + _size(p)
    return sorted((DiskItem(name=n, bytes=b) for n, b in totals.items()), key=lambda i: -i.bytes)


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
