"""The evaluation arms: interchangeable producers of plans, compared on the same cases.

    baseline       one LLM call with the request and no tools (spec arm 1)
    baseline_rag   LLM with retrieval but no solver (spec arm 2; needs Phase 5)
    waypoint       the full pipeline: the harness exactly as the worker runs it (spec arm 3)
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

Mode = Literal["full", "degraded", "basic", "infeasible", "failed"]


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
    city = trip.city.replace("-", " ").title()
    return f"{case.request}\n\nCity: {city}. Plan these dates: {dates}."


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


@dataclass
class WaypointArm:
    """The full pipeline, exactly as the worker runs a trip: harness.orchestrator.plan_request,
    with the same per-trip spend cap, time budget and circuit breakers. Told what every arm is
    told (baseline_user_message). The plan carries place ids, so the checker never has to guess
    a name; a basic-mode answer has no structured plan, so it scores as no plan."""

    name: str = "waypoint"
    deps: Callable[[], PipelineDeps] | None = None  # default: the real model, database and OSRM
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
            time_budget_seconds=settings.job_timeout_seconds * 0.9,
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
    return Plan.model_validate(
        {
            "hotel": hotel,
            "days": [
                {
                    "date": day.date,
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

    return PipelineDeps(Gateway(), PlaceRepository(conn, local_embedder()), ensure)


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
        return PendingArm("baseline_rag", "the retrieval layer (Phase 5)")
    if spec == "waypoint":
        return WaypointArm()
    if spec.startswith("replay:"):
        directory = Path(spec.removeprefix("replay:"))
        return ReplayArm(directory, name=f"replay:{directory.name}")
    raise ValueError(f"unknown arm {spec!r}: baseline, baseline_rag, waypoint, replay:<dir>")
