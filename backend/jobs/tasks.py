"""Worker tasks: plan a queued trip in the background (spec: Phase 7).

    plan_trip(trip_id)
      start      the trip goes queued -> running (attempts + 1)
      budget     the month's model spend so far caps this trip's spend, under LLM_TRIP_BUDGET_USD
      plan       harness.orchestrator.plan_request in a thread, each stage written to trip_events
                 (and NOTIFY'd) as it happens, each model call written to llm_calls as it's made
      save       the plan, constraints, days and stops in one transaction; status done

Any failure, including JOB_TIMEOUT_SECONDS passing, marks the trip failed with a reason and a
`failed` event. There is no automatic retry: a re-run spends model money again, and the harness
already degrades rather than raising for the failures it expects.
"""

import asyncio
import logging
import os
import threading
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any

import psycopg

from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.harness.cities import OnDemandCities
from backend.harness.orchestrator import plan_request
from backend.harness.verify import VerifyStage
from backend.jobs import store
from backend.jobs.app import PLAN_TRIP, TRIPS_QUEUE, app
from backend.llm.gateway import CallRecord, ChatClient, ChatResult, Gateway, Ledger
from backend.rates import RateTable
from backend.retrieval.queries import QueryEmbedder
from backend.retrieval.repository import PlaceRepository

logger = logging.getLogger(__name__)

Connect = Callable[[], AbstractContextManager[psycopg.Connection[Any]]]


@dataclass(frozen=True)
class Planner:
    """What a planning job runs with. Tests swap in a scripted model and a test database."""

    status_connection: Connect  # autocommit: status, events and spend are visible at once
    work_connection: Connect  # the harness's reads and the walking-time cache
    llm: ChatClient
    embedder: QueryEmbedder
    ensure_travel_times: Callable[[psycopg.Connection[Any]], Callable[[Sequence[str]], object]]
    trip_budget_usd: float
    monthly_budget_usd: float
    timeout_seconds: float
    today: Callable[[], date] = lambda: datetime.now(UTC).date()
    # A verification stage for one trip, given its recording model client. None: no verification.
    verification: Callable[[ChatClient], VerifyStage] | None = None
    # Today's exchange rates (fetched at most once a day, kept in the database). None: no rates.
    rates: Callable[[psycopg.Connection[Any]], RateTable | None] | None = None
    # Builds a city that isn't loaded, on the work connection (decision 8). None: no building.
    cities: Callable[[psycopg.Connection[Any]], OnDemandCities] | None = None
    build_seconds: float = 0  # added to the job's timeout when cities can be built

    @property
    def job_seconds(self) -> float:
        return self.timeout_seconds + (self.build_seconds if self.cities else 0)


@app.task(name=PLAN_TRIP, queue=TRIPS_QUEUE)
async def plan_trip(trip_id: str) -> None:
    await run_trip(trip_id, await asyncio.to_thread(shared_planner))


async def run_trip(trip_id: str, planner: Planner) -> None:
    try:
        await asyncio.wait_for(asyncio.to_thread(plan_once, trip_id, planner), planner.job_seconds)
        return
    except TimeoutError:
        reason = f"planning took longer than {planner.job_seconds:g}s"
    except Exception as exc:
        logger.exception("trip %s failed", trip_id)
        reason = f"{type(exc).__name__}: {exc}"
    # The planning thread can't be stopped, so it may still be running; the store's status guard
    # turns whatever it writes after this into a no-op.
    await asyncio.to_thread(_fail, trip_id, reason, planner)


def plan_once(trip_id: str, planner: Planner) -> None:
    with planner.status_connection() as db:
        request = store.start(db, trip_id)
        if request is None:
            logger.info("trip %s is not waiting to run; skipping", trip_id)
            return
        left = planner.monthly_budget_usd - store.month_spend_usd(db)
        if left <= 0:
            store.fail(
                db, trip_id, f"the ${planner.monthly_budget_usd:.2f} monthly budget is spent"
            )
            return

        llm = RecordingLLM(planner.llm, lambda call: store.record_call(db, trip_id, call))
        rates = None
        if planner.rates is not None:
            try:
                rates = planner.rates(db)
            except psycopg.Error:
                logger.exception("couldn't read exchange rates; planning without them")
        with planner.work_connection() as work:
            outcome = plan_request(
                request,
                llm,
                PlaceRepository(work, planner.embedder),
                planner.ensure_travel_times(work),
                today=planner.today(),
                max_cost_usd=min(planner.trip_budget_usd, left),
                on_event=lambda stage, detail: store.record_event(db, trip_id, stage, detail),
                # A little under the job's own timeout, so the harness degrades before it fires.
                time_budget_seconds=planner.timeout_seconds * 0.9,
                home_currency=store.home_currency(db, trip_id),
                rates=rates,
                cities=None if planner.cities is None else planner.cities(work),
                verification=None if planner.verification is None else planner.verification(llm),
            )
        if outcome.status == "failed":
            reason = outcome.events[-1][1] if outcome.events else "planning failed"
            store.fail(db, trip_id, reason, outcome.fallbacks)
        elif not store.save_outcome(db, trip_id, outcome):
            logger.warning("trip %s finished after it was marked failed; result dropped", trip_id)


@dataclass
class RecordingLLM:
    """Writes each model call as soon as it returns, so the month's spend is current for every
    other job, and a trip that crashes or times out still has its calls counted.

    Verification calls the model from several threads at once, all on the trip's one ledger, so
    each call made through here is recorded exactly once, by whichever thread sees it first."""

    inner: ChatClient
    record: Callable[[CallRecord], None]
    _recorded: set[int] = field(default_factory=set, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def chat(self, *, ledger: Ledger, **kwargs: Any) -> ChatResult:
        before = len(ledger.calls)
        try:
            return self.inner.chat(ledger=ledger, **kwargs)
        finally:
            with self._lock:
                for call in ledger.calls[before:]:
                    if id(call) not in self._recorded:
                        self._recorded.add(id(call))
                        self.record(call)


def _fail(trip_id: str, reason: str, planner: Planner) -> None:
    with planner.status_connection() as db:
        store.fail(db, trip_id, reason)


@lru_cache
def _planner() -> Planner:
    """The worker's real dependencies, built once per process: the embedding model loads once,
    and the gateway's and OSRM's circuit breakers see every job's failures."""
    from collections import defaultdict

    import httpx
    from timezonefinder import TimezoneFinder

    from backend.breaker import CircuitBreaker
    from backend.pipeline.matrix import ensure_walking_times
    from backend.rates import current_rates, fetch_open_er_api
    from backend.retrieval.queries import local_embedder
    from backend.verification.verifier import EvidenceCache

    settings = get_settings()
    # one per router (walking graph)
    osrm_breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker.from_settings)
    # Verification: one breaker per provider and one evidence cache, shared by every trip; each
    # trip gets its own provider, built on its recording client.
    verify_breakers: dict[str, CircuitBreaker] = {}
    evidence = EvidenceCache()
    fx_breaker = CircuitBreaker.from_settings()
    embedder = local_embedder()
    # On-demand cities: one HTTP client and timezone index per process, shared by every build.
    osm = httpx.Client(timeout=settings.on_demand_overpass_timeout_seconds + 30)
    zones = TimezoneFinder()
    assert embedder.encode_documents is not None

    def cities(conn: psycopg.Connection[Any]) -> OnDemandCities:
        return OnDemandCities(
            conn,
            osm,
            embedder.encode_documents,  # type: ignore[arg-type]
            settings.embedding_model,
            lambda lat, lon: zones.timezone_at(lat=lat, lng=lon),
            today=datetime.now(UTC).date(),
        )

    def osrm(conn: psycopg.Connection[Any]) -> Callable[[Sequence[str]], None]:
        def ensure(ids: Sequence[str]) -> None:
            try:
                ensure_walking_times(conn, ids, osrm_breakers)
            finally:
                conn.commit()  # keep what was routed even if another graph's router failed

        return ensure

    return Planner(
        status_connection=lambda: psycopg.connect(sync_database_url(), autocommit=True),
        work_connection=lambda: psycopg.connect(sync_database_url()),
        llm=Gateway(),
        embedder=embedder,
        ensure_travel_times=osrm,
        trip_budget_usd=settings.llm_trip_budget_usd,
        monthly_budget_usd=settings.llm_monthly_budget_usd,
        timeout_seconds=settings.job_timeout_seconds,
        verification=lambda llm: VerifyStage.from_settings(
            llm, breakers=verify_breakers, cache=evidence
        ),
        rates=lambda conn: current_rates(conn, fetch_open_er_api, fx_breaker),
        cities=cities,
        build_seconds=settings.on_demand_build_seconds,
    )


_planner_lock = threading.Lock()


def shared_planner() -> Planner:
    """The process's planner, built once: a trip that arrives while the warm start is still loading
    waits for it instead of loading the models a second time."""
    with _planner_lock:
        return _planner()


# The worker (compose sets PLANNER_WARM_START) loads the embedding model and the rest when it
# starts, so the first trip it takes doesn't wait for them while still showing as queued.
if os.environ.get("PLANNER_WARM_START", "").lower() == "true":
    threading.Thread(target=shared_planner, name="warm-planner", daemon=True).start()
