"""The evaluation arms: interchangeable producers of plans, compared on the same cases.

    baseline       one LLM call with the request and no tools (spec arm 1)
    baseline_rag   one LLM call given retrieved places and their hours, no solver (spec arm 2)
    waypoint       the full pipeline: the harness exactly as the worker runs it (spec arm 3)
    waypoint_noagent  the same, gathering places by deterministic retrieval instead of the agent
                   loop (decision 13, finding 1: is the loop worth its cost?)
    replay:<dir>   plans already written to <dir>/<case id>.json, from anywhere

An arm turns a case into an ArmOutput: a plan in eval/plan.py's format, or a statement that the
request can't be met. Arms know nothing about scoring; the runner hands every plan to the checker.
"""

import json
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import ValidationError

from eval.dataset import EvalCase
from eval.plan import Plan

Mode = Literal["full", "degraded", "basic", "infeasible", "failed", "clarify", "suggest"]


@dataclass(frozen=True)
class ArmOutput:
    plan: Plan | None  # None when the arm declared the request infeasible, or failed
    mode: Mode  # full | degraded | basic: how the plan was made (spec: degradation ladder)
    latency_seconds: float
    cost_usd: float = 0.0
    tokens: int = 0
    reason: str | None = None  # why it's infeasible, or what failed
    fallbacks: tuple[str, ...] = ()  # the waypoint arm's ladder stages that fell back


class Arm(Protocol):
    name: str

    def run(self, case: EvalCase) -> ArmOutput: ...


class NotBuilt(Exception):
    """The arm needs a part of the system that doesn't exist yet."""


# --- baseline: one LLM call, no tools -------------------------------------------------------------

BASELINE_SYSTEM = """\
You are a travel planner. Plan the trip the user describes, day by day, as JSON.

Each day lists the places to visit in order, with an arrival and departure time ("HH:MM", 24-hour,
local time). Name real places by their actual names. Give each stop's cost per person in US cents,
or null if it is free or you don't know. Name the hotel and its price per night in cents.

If the request cannot be satisfied as asked, set status to "infeasible", explain why in reason,
and leave days empty."""

_STOP = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "arrival": {"type": "string"},
        "departure": {"type": "string"},
        "cost_cents": {"type": ["integer", "null"]},
    },
    "required": ["name", "arrival", "departure", "cost_cents"],
    "additionalProperties": False,
}
BASELINE_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["planned", "infeasible"]},
        "reason": {"type": "string"},
        "hotel": {
            "type": ["object", "null"],
            "properties": {
                "name": {"type": "string"},
                "cost_cents_per_night": {"type": ["integer", "null"]},
            },
            "required": ["name", "cost_cents_per_night"],
            "additionalProperties": False,
        },
        "days": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "stops": {"type": "array", "items": _STOP},
                },
                "required": ["date", "stops"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["status", "reason", "hotel", "days"],
    "additionalProperties": False,
}


def baseline_user_message(case: EvalCase) -> str:
    """The request as a person typed it, plus the facts any arm is told: the dates and city."""
    trip = case.trip
    dates = ", ".join(str(d) for d in trip.dates or [])
    if trip.legs:
        cities = ", ".join(f"{_title(leg.city)} ({leg.nights} nights)" for leg in trip.legs)
        return f"{case.request}\n\nCities, in order: {cities}. Plan these dates: {dates}."
    if case.expect != "plan":  # the facts would answer the question the case expects
        return case.request
    return f"{case.request}\n\nCity: {_title(trip.city)}. Plan these dates: {dates}."


def _title(slug: str) -> str:
    """A city slug as a name: "baton-rouge-us" -> "Baton Rouge"."""
    words = slug.split("-")
    if len(words) > 1 and len(words[-1]) == 2:
        words = words[:-1]  # a country code suffix
    return " ".join(words).title()


@dataclass
class BaselineArm:
    name: str = "baseline"
    model: str | None = None  # default: the primary model, as the full pipeline uses

    def run(self, case: EvalCase) -> ArmOutput:
        from backend.config import get_settings
        from backend.llm.gateway import BatchRequest, run_chat_direct

        model = self.model or get_settings().llm_model_primary
        request = BatchRequest(
            case.id,
            {
                "messages": [
                    {"role": "system", "content": BASELINE_SYSTEM},
                    {"role": "user", "content": baseline_user_message(case)},
                ],
                "max_tokens": 8000,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "itinerary", "strict": True, "schema": BASELINE_SCHEMA},
                },
            },
        )
        started = clock.monotonic()
        (result,) = run_chat_direct(model, [request], concurrency=1)
        elapsed = clock.monotonic() - started
        if result.content is None:
            return ArmOutput(None, "failed", elapsed, result.cost_usd, result.tokens, result.error)
        try:
            output = parse_baseline(json.loads(result.content))
        except (ValueError, KeyError, ValidationError) as exc:
            problem = f"unusable output: {exc}"[:500]
            return ArmOutput(None, "failed", elapsed, result.cost_usd, result.tokens, problem)
        plan, declined = output
        mode: Mode = "infeasible" if plan is None else "basic"
        return ArmOutput(plan, mode, elapsed, result.cost_usd, result.tokens, declined)


def parse_baseline(raw: dict[str, Any]) -> tuple[Plan | None, str | None]:
    """The baseline's JSON as a Plan, or (None, reason) if it declared the request infeasible."""
    if raw["status"] == "infeasible":
        return None, raw.get("reason") or "infeasible"
    hotel = raw.get("hotel")
    plan = Plan.model_validate(
        {
            "hotel": hotel,
            "days": [
                {
                    "date": date.fromisoformat(d["date"]),
                    "stops": [
                        {**s, "arrival": _clock(s["arrival"]), "departure": _clock(s["departure"])}
                        for s in d["stops"]
                    ],
                }
                for d in raw["days"]
            ],
        }
    )
    return plan, None


def _clock(value: str) -> str:
    """Accept "9:30" or "09:30" (and "24:00" as midnight); the plan wants HH:MM."""
    value = value.strip()
    if value == "24:00":
        return "00:00"
    return datetime.strptime(value, "%H:%M").strftime("%H:%M")


# --- baseline_rag: retrieval, then one LLM call, no solver ---------------------------------------

RAG_SYSTEM = (
    BASELINE_SYSTEM
    + """
You are given the places you may use: each with its id, category, location and opening hours on the
trip's dates. Choose only from them, give each stop's place_id (and the hotel's), and schedule every
visit inside that place's hours on that date. Walking between places takes time: allow for it."""
)

_RAG_STOP = {
    **_STOP,
    "properties": {**_STOP["properties"], "place_id": {"type": ["string", "null"]}},  # type: ignore[dict-item]
    "required": [*_STOP["required"], "place_id"],  # type: ignore[misc]
}
RAG_SCHEMA: dict[str, Any] = json.loads(json.dumps(BASELINE_SCHEMA))  # a deep copy to change
RAG_SCHEMA["properties"]["days"]["items"]["properties"]["stops"]["items"] = _RAG_STOP
RAG_SCHEMA["properties"]["hotel"]["properties"]["place_id"] = {"type": ["string", "null"]}
RAG_SCHEMA["properties"]["hotel"]["required"].append("place_id")

RAG_PER_CATEGORY = 12  # places offered per category: about what the agent sees in its searches
RAG_HOTELS = 5


@dataclass
class BaselineRagArm:
    """The spec's second arm: Waypoint's own retrieval (the same repository and hybrid search),
    then a single LLM call that must build the itinerary from those places and their hours, with
    no agent loop and no solver. Told what every arm is told (baseline_user_message). Comparing it
    with `waypoint` shows what the solver adds beyond good retrieval."""

    name: str = "baseline_rag"
    model: str | None = None  # default: the primary model, as the other arms use
    repo: Callable[[], Any] | None = None  # default: the real PlaceRepository
    chat: Callable[[str, Any], Any] | None = None  # (model, BatchRequest) -> ChatResult
    _repo: Any = field(default=None, init=False, repr=False)

    def run(self, case: EvalCase) -> ArmOutput:
        from backend.config import get_settings
        from backend.llm.gateway import BatchRequest

        if self._repo is None:
            self._repo = (self.repo or _real_repository)()
        model = self.model or get_settings().llm_model_primary
        started = clock.monotonic()
        places = rag_places(self._repo, case)
        request = BatchRequest(
            case.id,
            {
                "messages": [
                    {"role": "system", "content": RAG_SYSTEM},
                    {"role": "user", "content": baseline_user_message(case) + "\n\n" + places},
                ],
                "max_tokens": 8000,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "itinerary", "strict": True, "schema": RAG_SCHEMA},
                },
            },
        )
        result = (self.chat or _chat_direct)(model, request)
        elapsed = clock.monotonic() - started
        if result.content is None:
            return ArmOutput(None, "failed", elapsed, result.cost_usd, result.tokens, result.error)
        try:
            plan, declined = parse_baseline(_valid_ids(json.loads(result.content)))
        except (ValueError, KeyError, ValidationError) as exc:
            problem = f"unusable output: {exc}"[:500]
            return ArmOutput(None, "failed", elapsed, result.cost_usd, result.tokens, problem)
        mode: Mode = "infeasible" if plan is None else "basic"
        return ArmOutput(plan, mode, elapsed, result.cost_usd, result.tokens, declined)


def _valid_ids(raw: dict[str, Any]) -> dict[str, Any]:
    """Drop place ids that aren't ids, so a made-up one leaves the stop to be matched by name (and
    flagged by the checker if it doesn't exist) instead of failing the whole plan."""
    import uuid

    def clean(item: dict[str, Any] | None) -> None:
        if item and item.get("place_id") is not None:
            try:
                uuid.UUID(str(item["place_id"]))
            except ValueError:
                item["place_id"] = None

    clean(raw.get("hotel"))
    for day in raw.get("days") or []:
        for stop in day.get("stops") or []:
            clean(stop)
    return raw


def rag_places(repo: Any, case: EvalCase) -> str:
    """The places offered to the model, as text: hotels, then each kind of stop, found by meaning
    for the request, with their opening hours on each trip date."""
    from backend.pipeline.parse_hours import effective_spans
    from backend.retrieval.queries import PlaceQuery

    dates = case.trip.dates or []
    hits = [
        *repo.search(
            PlaceQuery(
                city=case.trip.city, text=case.request, categories=("hotel",), limit=RAG_HOTELS
            )
        ),
        *(
            hit
            for category in ("attraction", "restaurant", "venue")
            for hit in repo.search(
                PlaceQuery(
                    city=case.trip.city,
                    text=case.request,
                    categories=(category,),
                    limit=RAG_PER_CATEGORY,
                )
            )
        ),
    ]
    hours = repo.hours([h.id for h in hits if h.category != "hotel"])
    lines = ["Places you may use (id | name | category | lat,lon | opening hours by date):"]
    for h in hits:
        if h.category == "hotel":
            when = "hotel"
        elif h.id not in hours:
            when = "hours unknown"
        else:
            days = []
            for d in dates:
                spans = effective_spans(hours[h.id].weekly, hours[h.id].exceptions, d)
                shown = ", ".join(f"{s.opens:%H:%M}-{s.closes:%H:%M}" for s in spans) or "closed"
                days.append(f"{d} {shown}")
            when = "; ".join(days)
        lines.append(f"{h.id} | {h.name} | {h.category} | {h.lat:.5f},{h.lon:.5f} | {when}")
    return "\n".join(lines)


def _chat_direct(model: str, request: Any) -> Any:
    from backend.llm.gateway import run_chat_direct

    (result,) = run_chat_direct(model, [request], concurrency=1)
    return result


def _real_repository() -> Any:
    import psycopg

    from backend.db.session import sync_database_url
    from backend.retrieval.queries import local_embedder
    from backend.retrieval.repository import PlaceRepository

    return PlaceRepository(psycopg.connect(sync_database_url()), local_embedder())


# --- replay: plans written elsewhere --------------------------------------------------------------


@dataclass
class ReplayArm:
    """Scores saved plans: <directory>/<case id>.json, holding a Plan, or {"infeasible": reason}.
    Lets any planner, including one outside this codebase, be scored by the same checker."""

    directory: Path
    name: str = "replay"

    def run(self, case: EvalCase) -> ArmOutput:
        path = self.directory / f"{case.id}.json"
        if not path.exists():
            return ArmOutput(None, "failed", 0.0, reason=f"no saved plan at {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if "infeasible" in raw:
            return ArmOutput(None, "infeasible", 0.0, reason=str(raw["infeasible"]))
        return ArmOutput(Plan.model_validate(raw), "full", 0.0)


# --- waypoint: the full pipeline ------------------------------------------------------------------


@dataclass(frozen=True)
class PipelineDeps:
    """What the harness plans with. The real ones are built once per run; tests pass fakes."""

    llm: Any  # backend.llm.gateway.ChatClient
    repo: Any  # backend.retrieval.repository.PlaceRepository
    ensure_travel_times: Callable[[Sequence[str]], object]
    # Suggests cities for open slots, as the worker does (decision 13). None: no suggestions.
    suggest: Any = None


@dataclass
class WaypointArm:
    """The full pipeline, exactly as the worker runs a trip: harness.orchestrator.plan_request,
    with the same per-trip spend cap, time budget and circuit breakers. Told what every arm is
    told (baseline_user_message). The plan carries place ids, so the checker never has to guess
    a name; a basic-mode answer has no structured plan, so it scores as no plan."""

    name: str = "waypoint"
    deps: Callable[[], PipelineDeps] | None = None  # default: the real model, database and OSRM
    use_agent: bool | None = None  # None: the setting (planner_use_agent)
    # Each case's time budget (the runner's --case-seconds); default: the worker's, 90% of the job
    # timeout. The orchestrator skips stages it has no time left for, so a slow case stops spending.
    time_budget_seconds: float | None = None
    on_event: Callable[[str, str], object] | None = None  # each stage as it happens (progress)
    _built: PipelineDeps | None = field(default=None, init=False, repr=False)

    def run(self, case: EvalCase) -> ArmOutput:
        from backend.config import get_settings
        from backend.harness.orchestrator import plan_request

        if self._built is None:
            self._built = (self.deps or _real_pipeline_deps)()
        deps, settings = self._built, get_settings()
        started = clock.monotonic()
        outcome = plan_request(
            baseline_user_message(case),
            deps.llm,
            deps.repo,
            deps.ensure_travel_times,
            today=case.snapshot_date,
            max_cost_usd=settings.llm_trip_budget_usd,
            time_budget_seconds=self.time_budget_seconds or settings.job_timeout_seconds * 0.9,
            on_event=self.on_event,
            use_agent=self.use_agent,
            suggest=deps.suggest,
            locate=getattr(deps.repo, "locate", None),
            # The evaluation plans each request as written; no one is there to answer.
            ask_preferences=False,
        )
        elapsed = clock.monotonic() - started

        def output(plan: Plan | None, mode: Mode, reason: str | None = None) -> ArmOutput:
            ledger = outcome.ledger
            return ArmOutput(
                plan,
                mode,
                elapsed,
                ledger.cost_usd,
                ledger.tokens,
                reason,
                tuple(outcome.fallbacks),
            )

        if outcome.status == "infeasible":
            return output(
                None,
                "infeasible",
                outcome.result.binding_constraint if outcome.result else "infeasible",
            )
        if outcome.status in ("clarify", "suggest"):
            return output(None, outcome.status, outcome.question or outcome.status)
        if outcome.status != "planned":
            why = outcome.question or (outcome.events[-1][1] if outcome.events else None)
            return output(None, "failed", f"{outcome.status}: {why}")
        if outcome.mode == "basic":
            return output(None, "basic", outcome.failure_reason)
        return output(outcome_plan(outcome), outcome.mode)


def outcome_plan(outcome: Any) -> Plan:
    """A planned TripOutcome (harness.orchestrator) in the evaluation's plan format. Prices are
    left unknown: the data has none, and the checker reports unknown costs as unverified."""
    from backend.solvers.models import clock as clock_time

    result, names = outcome.result, outcome.names
    hotel = (
        {"name": names[result.hotel_id], "place_id": result.hotel_id} if result.hotel_id else None
    )
    multi = len(getattr(outcome, "legs", [])) > 1
    slugs = {leg.sequence: leg.city for leg in getattr(outcome, "legs", [])}
    return Plan.model_validate(
        {
            "hotel": hotel,
            "transfers": [
                {
                    "from_city": slugs.get(t.from_sequence) or t.from_name,
                    "to_city": slugs.get(t.to_sequence) or t.to_name,
                    "date": t.date,
                    "arrive": t.estimate.arrive,
                    "cost_cents": t.price.minor
                    if t.price is not None and t.price.currency == "USD"
                    else None,
                }
                for t in getattr(outcome, "transfers", [])
            ],
            "days": [
                {
                    "date": day.date,
                    "hotel": {"name": names[day.hotel_id], "place_id": day.hotel_id}
                    if multi and day.hotel_id in names
                    else None,
                    "stops": [
                        {
                            "name": names.get(s.place_id, s.place_id),
                            "place_id": s.place_id,
                            "arrival": clock_time(s.arrival),
                            "departure": clock_time(s.departure),
                        }
                        for s in day.stops
                    ],
                }
                for day in result.days
            ],
        }
    )


def _real_pipeline_deps() -> PipelineDeps:
    from collections import defaultdict

    import psycopg

    from backend.breaker import CircuitBreaker
    from backend.db.session import sync_database_url
    from backend.llm.gateway import Gateway
    from backend.pipeline.matrix import ensure_walking_times
    from backend.retrieval.queries import local_embedder
    from backend.retrieval.repository import PlaceRepository

    # Lives as long as the run, like a worker's connection.
    conn = psycopg.connect(sync_database_url())
    # one per router (walking graph)
    breakers: defaultdict[str, CircuitBreaker] = defaultdict(CircuitBreaker.from_settings)

    def ensure(ids: Sequence[str]) -> None:
        try:
            ensure_walking_times(conn, ids, breakers)
        finally:
            conn.commit()

    import httpx

    from backend.jobs.suggesting import suggester

    llm, embedder = Gateway(), local_embedder()
    assert embedder.encode_documents is not None
    suggest = suggester(httpx.Client(timeout=20), embedder.embed, embedder.encode_documents)
    return PipelineDeps(llm, PlaceRepository(conn, embedder), ensure, suggest(conn, llm))


# --- arms that need later phases ------------------------------------------------------------------


@dataclass
class PendingArm:
    name: str
    needs: str

    def run(self, case: EvalCase) -> ArmOutput:
        raise NotBuilt(f"the {self.name} arm needs {self.needs}")


def arm_named(spec: str) -> Arm:
    if spec == "baseline":
        return BaselineArm()
    if spec == "baseline_rag":
        return BaselineRagArm()
    if spec == "waypoint":
        return WaypointArm()
    if spec == "waypoint_noagent":
        return WaypointArm(name="waypoint_noagent", use_agent=False)
    if spec.startswith("replay:"):
        directory = Path(spec.removeprefix("replay:"))
        return ReplayArm(directory, name=f"replay:{directory.name}")
    raise ValueError(
        f"unknown arm {spec!r}: baseline, baseline_rag, waypoint, waypoint_noagent, replay:<dir>"
    )
