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
from backend.harness.orchestrator import TripOutcome, plan_request
from backend.harness.verify import VerifyStage
from backend.jobs import store
from backend.jobs.app import FINISH_TRIP, PLAN_LEG, PLAN_TRIP, TRIPS_QUEUE, app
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
    # Suggests cities for open slots (decision 13), on the work connection with the trip's
    # recording client. None: no suggestions (the named cities are planned).
    suggest: Callable[[psycopg.Connection[Any], ChatClient], Any] | None = None
    build_seconds: float = 0  # added to the job's timeout when cities can be built
    # Plan a multi-city trip's legs in their own jobs, at once (decision 13). False: one after
    # another in the trip's job (tests, and a worker without spare capacity).
    fan_out: bool = False

    @property
    def job_seconds(self) -> float:
        return self.timeout_seconds + (self.build_seconds if self.cities else 0)


@app.task(name=PLAN_TRIP, queue=TRIPS_QUEUE)
async def plan_trip(trip_id: str) -> None:
    await run_trip(trip_id, await asyncio.to_thread(shared_planner))


class _Deadline:
    """The job's time limit. It starts at the planner's job_seconds; a multi-city trip extends it
    once it knows its legs (each gets the time a one-city trip gets: decision 13), so a one-city
    trip keeps exactly the limit it had."""

    def __init__(self, seconds: float, clock: Callable[[], float]):
        self.limit, self.started, self.clock = seconds, clock(), clock
        self._lock = threading.Lock()

    def extend(self, seconds: float) -> None:
        with self._lock:
            self.limit += seconds

    def left(self) -> float:
        with self._lock:
            return self.started + self.limit - self.clock()


async def run_trip(trip_id: str, planner: Planner) -> None:
    loop = asyncio.get_running_loop()
    deadline = _Deadline(planner.job_seconds, loop.time)
    work = asyncio.ensure_future(asyncio.to_thread(plan_once, trip_id, planner, deadline.extend))
    try:
        while not work.done():
            left = deadline.left()
            if left <= 0:
                raise TimeoutError
            await asyncio.wait({work}, timeout=left)
        legs = work.result()
        for sequence in legs:  # a multi-city trip: one job per leg, planned at once
            await app.configure_task(PLAN_LEG, queue=TRIPS_QUEUE).defer_async(
                trip_id=trip_id, sequence=sequence
            )
        return
    except TimeoutError:
        reason = f"planning took longer than {deadline.limit:g}s"
    except Exception as exc:
        logger.exception("trip %s failed", trip_id)
        reason = f"{type(exc).__name__}: {exc}"
    # The planning thread can't be stopped, so it may still be running; the store's status guard
    # turns whatever it writes after this into a no-op.
    await asyncio.to_thread(_fail, trip_id, reason, planner)


def plan_once(
    trip_id: str, planner: Planner, extend: Callable[[float], object] | None = None
) -> list[int]:
    """Plan the trip; for a multi-city trip handed to one job per leg, the legs to queue."""
    fanned: list[int] = []

    def fan_out(outcome: TripOutcome, works: list[Any]) -> None:
        if store.save_fan_out(db, trip_id, outcome, works):
            fanned.extend(w.leg.sequence for w in works)

    with planner.status_connection() as db:
        request = store.start(db, trip_id)
        if request is None:
            logger.info("trip %s is not waiting to run; skipping", trip_id)
            return []
        left = planner.monthly_budget_usd - store.month_spend_usd(db)
        if left <= 0:
            store.fail(
                db, trip_id, f"the ${planner.monthly_budget_usd:.2f} monthly budget is spent"
            )
            return []

        llm = RecordingLLM(planner.llm, lambda call: store.record_call(db, trip_id, call))
        rates = None
        if planner.rates is not None:
            try:
                rates = planner.rates(db)
            except psycopg.Error:
                logger.exception("couldn't read exchange rates; planning without them")
        card, chosen = store.trip_inputs(db, trip_id)
        use_agent, asked = store.planning_choices(db, trip_id)
        with planner.work_connection() as work:
            repo = PlaceRepository(work, planner.embedder)
            outcome = plan_request(
                request,
                llm,
                repo,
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
                card=card,
                chosen=chosen,
                suggest=None if planner.suggest is None else planner.suggest(work, llm),
                locate=repo.locate,
                month_left_usd=left,
                # Each leg after the first gets a one-city trip's time (decision 13).
                on_legs=None
                if extend is None or planner.fan_out
                else lambda legs: extend((legs - 1) * planner.job_seconds),
                fan_out=fan_out if planner.fan_out else None,
                use_agent=use_agent,
                asked=asked,
            )
        if outcome.status == "fanned_out":
            return fanned
        if outcome.status == "failed":
            reason = outcome.events[-1][1] if outcome.events else "planning failed"
            store.fail(db, trip_id, reason, outcome.fallbacks)
        elif not store.save_outcome(db, trip_id, outcome):
            logger.warning("trip %s finished after it was marked failed; result dropped", trip_id)
    return []


# --- a multi-city trip's legs, each its own job, then the join (decision 13) ---------------------


@app.task(name=PLAN_LEG, queue=TRIPS_QUEUE)
async def plan_leg(trip_id: str, sequence: int) -> None:
    await run_leg_job(trip_id, sequence, await asyncio.to_thread(shared_planner))


@app.task(name=FINISH_TRIP, queue=TRIPS_QUEUE)
async def finish_trip(trip_id: str) -> None:
    await run_finish(trip_id, await asyncio.to_thread(shared_planner))


async def run_leg_job(trip_id: str, sequence: int, planner: Planner) -> None:
    """Plan one leg, within a one-city trip's time limit; the last leg to finish queues the join.
    A leg that fails is recorded as failed and still counts, so the trip always finishes."""
    try:
        last = await asyncio.wait_for(
            asyncio.to_thread(leg_once, trip_id, sequence, planner), planner.job_seconds
        )
    except Exception as exc:  # its time limit included: the rest of the trip goes on
        if not isinstance(exc, TimeoutError):
            logger.exception("leg %s of trip %s failed", sequence, trip_id)
        reason = (
            f"planning this city took longer than {planner.job_seconds:g}s"
            if isinstance(exc, TimeoutError)
            else f"{type(exc).__name__}: {exc}"
        )
        last = await asyncio.to_thread(_leg_failed, trip_id, sequence, reason, planner)
    if last:
        await app.configure_task(FINISH_TRIP, queue=TRIPS_QUEUE).defer_async(trip_id=trip_id)


def _leg_failed(trip_id: str, sequence: int, reason: str, planner: Planner) -> bool | None:
    with planner.status_connection() as db:
        store.record_event(db, trip_id, "degraded", f"city {sequence}: {reason}")
        return store.leg_failed(db, trip_id, sequence, reason)


def leg_once(trip_id: str, sequence: int, planner: Planner) -> bool | None:
    """Plan leg `sequence` of a fanned-out trip and save it. Whether it was the last to finish."""
    import time as clock

    from backend.harness import legs
    from backend.harness.orchestrator import AGENT_CHAIN
    from backend.money import Money

    settings = get_settings()
    with planner.status_connection() as db:
        claimed = store.leg_work(db, trip_id, sequence)
        if claimed is None:
            return None
        row, trip = claimed
        left = planner.monthly_budget_usd - store.month_spend_usd(db)
        if left <= 0:
            return store.leg_failed(db, trip_id, sequence, "the monthly budget is spent")
        llm = RecordingLLM(planner.llm, lambda call: store.record_call(db, trip_id, call))
        rates = None
        if planner.rates is not None:
            try:
                rates = planner.rates(db)
            except psycopg.Error:
                logger.exception("couldn't read exchange rates; planning without them")
        budget = row["budget"]
        leg = legs.LegOutcome(
            row["sequence"],
            row["name"],
            row["start_date"],
            row["nights"],
            budget=None if budget is None else Money(int(budget[0]), budget[1]),
        )
        work = legs.LegWork.from_json(leg, row["inputs"])
        with planner.work_connection() as conn:
            sub = legs.run_leg(
                work,
                llm=llm,
                ledger=Ledger(cap_usd=min(settings.llm_leg_budget_usd, left)),
                repo=PlaceRepository(conn, planner.embedder),
                ensure_travel_times=planner.ensure_travel_times(conn),
                today=planner.today(),
                chain_options=AGENT_CHAIN,
                time_budget_seconds=planner.timeout_seconds * 0.9,
                now=clock.monotonic,
                verification=None if planner.verification is None else planner.verification(llm),
                rates=rates,
                cities=None if planner.cities is None else planner.cities(conn),
                on_event=lambda stage, detail: store.record_event(db, trip_id, stage, detail),
                home_currency=trip["home_currency"],
                use_agent=trip["use_agent"],
            )
        return store.save_leg(db, trip_id, sequence, sub, leg, legs.leg_facts(sub, leg))


async def run_finish(trip_id: str, planner: Planner) -> None:
    try:
        await asyncio.wait_for(asyncio.to_thread(finish_once, trip_id, planner), FINISH_SECONDS)
        return
    except TimeoutError:
        reason = f"joining the cities took longer than {FINISH_SECONDS:g}s"
    except Exception as exc:
        logger.exception("joining trip %s failed", trip_id)
        reason = f"{type(exc).__name__}: {exc}"
    await asyncio.to_thread(_fail, trip_id, reason, planner)


# Room for the explanation call (LLM_TIMEOUT_SECONDS) and the writes around it.
FINISH_SECONDS = 150.0


def finish_once(trip_id: str, planner: Planner) -> None:
    """Join a fanned-out trip once every leg is planned: one status, mode and explanation."""
    import time as clock

    from backend.harness import legs
    from backend.harness.constraints import TripConstraints
    from backend.harness.orchestrator import _Budget
    from backend.money import format_minor

    settings = get_settings()
    with planner.status_connection() as db:
        data = store.fan_in(db, trip_id)
        if data is None:
            return
        left = planner.monthly_budget_usd - store.month_spend_usd(db)
        llm = RecordingLLM(planner.llm, lambda call: store.record_call(db, trip_id, call))
        outcome = TripOutcome(
            data["request"],
            ledger=Ledger(cap_usd=max(0.0, min(settings.llm_trip_overhead_usd, left))),
            on_event=lambda stage, detail: store.record_event(db, trip_id, stage, detail),
        )
        trip = next((leg["trip"] for leg in data["legs"] if leg["trip"]), None)
        outcome.constraints = None if trip is None else TripConstraints.model_validate(trip)
        summary = legs.fan_in_summary(data["legs"], data["fallbacks"])
        outcome.fallbacks = summary["fallbacks"]
        explanation = None
        if summary["status"] != "failed":
            transfers = [
                {
                    "from": a,
                    "to": b,
                    "date": str(day),
                    "mode": mode,
                    "minutes": minutes,
                    "price_per_traveler": None
                    if price is None
                    else format_minor(int(price), currency),
                }
                for a, b, day, mode, minutes, price, currency in data["transfers"]
            ]
            explanation = legs.explain_trip(
                llm,
                outcome,
                [leg["facts"] for leg in data["legs"]],
                transfers,
                _Budget(clock.monotonic() + settings.llm_timeout_seconds + 5, clock.monotonic),
            )
            store.record_event(db, trip_id, "rendered", f"{len(explanation)} characters")
        if summary["status"] == "failed":
            store.fail(db, trip_id, summary["failure_reason"] or "no city could be planned")
            return
        store.finish_fan_out(
            db,
            trip_id,
            status=summary["status"],
            mode=summary["mode"],
            fallbacks=outcome.fallbacks,
            failure_reason=summary["failure_reason"],
            walking_times=summary["walking_times"],
            binding=summary["binding"],
            explanation=explanation,
            fx_rate_date=summary["fx_rate_date"],
        )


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
    from backend.jobs.suggesting import suggester
    from backend.pipeline.matrix import ensure_walking_times
    from backend.rates import current_rates, fetch_open_er_api
    from backend.retrieval.queries import local_embedder
    from backend.verification.verifier import SharedEvidenceCache

    settings = get_settings()
    # one per router (walking graph)
    osrm_breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker.from_settings)
    # Verification: one breaker per provider and one evidence cache, shared by every trip; each
    # trip gets its own provider, built on its recording client.
    verify_breakers: dict[str, CircuitBreaker] = {}
    # Shared through Postgres by every worker and kept across restarts (decision 13, finding 3).
    evidence = SharedEvidenceCache(
        connect=lambda: psycopg.connect(sync_database_url(), autocommit=True)
    )
    fx_breaker = CircuitBreaker.from_settings()
    embedder = local_embedder()
    # On-demand cities: one HTTP client and timezone index per process, shared by every build.
    osm = httpx.Client(timeout=settings.on_demand_overpass_timeout_seconds + 30)
    zones = TimezoneFinder()
    assert embedder.encode_documents is not None

    from backend.jobs.geofabrik_fallback import fallback_builder

    fallback = (
        fallback_builder(lambda: psycopg.connect(sync_database_url()))
        if settings.geofabrik_fallback
        else None
    )

    def cities(conn: psycopg.Connection[Any]) -> OnDemandCities:
        return OnDemandCities(
            conn,
            osm,
            embedder.encode_documents,  # type: ignore[arg-type]
            settings.embedding_model,
            lambda lat, lon: zones.timezone_at(lat=lat, lng=lon),
            today=datetime.now(UTC).date(),
            fallback=fallback,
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
        fan_out=True,
        suggest=suggester(
            httpx.Client(timeout=20),
            embedder.embed,
            embedder.encode_documents,
        ),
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
