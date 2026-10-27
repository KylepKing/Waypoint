"""Stage sequencing: a plain-English request to a solved, explained itinerary (spec: Phase 6).

    parse -> resolve city and named places -> retrieve and solve (agent loop) -> explain

Each stage records an event; the harness, not the stages, decides what happens when one fails:

- parse can't settle the request: status "clarify", with the question to ask
- the city isn't loaded: status "unsupported_city" (DECISIONS.md decision 8 will build it instead)
- the agent loop fails or stops without a plan: a deterministic retrieval (one search per interest,
  food and lodging) is solved instead, and the trip is marked degraded
- too few places to visit: one broad search (backend/harness/relax.py), then degraded
- the plan is infeasible: relax the lowest-priority binding constraint and re-solve, reporting
  each step in the explanation; the plan stays full
- the explanation call fails: a plain template explanation, so the plan still goes out

Basic mode (spec: degradation and fallback) is the last rung: one model call that writes a plain
itinerary from the raw request, with no retrieval, solving or verification, under a notice that
says so. It replaces the pipeline when
- the parse call exhausts the gateway's retries (and if the basic call fails too, the trip fails)
- the database fails while resolving, retrieving or solving
A solved plan is never swapped for a basic one: once there is a plan, later failures only degrade
it. A spent budget fails the trip rather than spending more.

Synchronous; backend/jobs runs it as a background job, streaming events through `on_event`.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

import psycopg

from backend.config import get_settings
from backend.harness import prompts, relax
from backend.harness.constraints import ClarificationNeeded, TripConstraints, parse_request
from backend.harness.loop import LoopResult, run_loop
from backend.harness.tools import TripState, solve_itinerary, summarize
from backend.llm.gateway import BudgetExceeded, ChatClient, Ledger, LLMUnavailable
from backend.retrieval.queries import PlaceHit, PlaceQuery
from backend.retrieval.repository import PlaceRepository
from backend.solvers import chain
from backend.solvers.itinerary import SolveOptions
from backend.solvers.models import SolveResult

Status = Literal["planned", "infeasible", "clarify", "unsupported_city", "failed"]
Mode = Literal["full", "degraded", "basic"]

# The spec's wording, verbatim. Code puts it above every basic itinerary; the model never writes it.
BASIC_NOTICE = (
    "The full planning pipeline didn't finish, so this is a basic AI-generated itinerary. Opening"
    " hours, travel times, and prices haven't been verified, so please double-check before you go."
)

# The agent's solve runs inside the wall-clock cap, so it gets a tighter budget than offline use.
AGENT_CHAIN = chain.ChainOptions(
    routing=SolveOptions(time_limit_seconds=8), tier2_max_hotels=6, tier2_budget_seconds=15
)
MEANING_MIN = 0.6
MEANING_MARGIN = 0.1
FOOD_WORDS = ("food", "eat", "restaurant", "cuisine", "dining", "creole", "cajun", "seafood")


@dataclass
class TripOutcome:
    request: str
    status: Status = "failed"
    mode: Mode = "full"
    failure_reason: str | None = None  # why the trip is degraded or basic: the first failure
    constraints: TripConstraints | None = None
    city: str | None = None  # the loaded city's slug, once resolved
    question: str | None = None
    result: SolveResult | None = None
    names: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)
    explanation: str | None = None
    events: list[tuple[str, str]] = field(default_factory=list)  # (stage, what happened)
    ledger: Ledger = field(default_factory=Ledger)
    prompt_versions: dict[str, str] = field(default_factory=dict)
    loop: LoopResult | None = None
    relaxed: list[str] = field(default_factory=list)  # constraints given up to make the plan fit
    # Called with each event as it happens, so a job can stream progress (Phase 7).
    on_event: Callable[[str, str], object] | None = field(default=None, repr=False)

    def event(self, stage: str, detail: str) -> None:
        self.events.append((stage, detail))
        if self.on_event is not None:
            self.on_event(stage, detail)

    def degrade(self, reason: str) -> None:
        self.event("degraded", reason)
        if self.mode == "full":
            self.mode = "degraded"
        self.failure_reason = self.failure_reason or reason


def plan_request(
    request: str,
    llm: ChatClient,
    repo: PlaceRepository,
    ensure_travel_times: Callable[[Sequence[str]], object],
    *,
    today: date,
    max_cost_usd: float = 1.0,
    chain_options: chain.ChainOptions = AGENT_CHAIN,
    on_event: Callable[[str, str], object] | None = None,
) -> TripOutcome:
    outcome = TripOutcome(request, ledger=Ledger(cap_usd=max_cost_usd), on_event=on_event)
    outcome.prompt_versions = {
        n: prompts.load(n).id for n in ("parse", "agent", "explain", "basic")
    }

    # 1. parse
    try:
        constraints = parse_request(
            request, llm, outcome.ledger, today=today, cities=repo.city_names()
        )
    except ClarificationNeeded as asked:
        outcome.status, outcome.question = "clarify", asked.question
        outcome.event("parsed", f"needs clarification: {asked.question}")
        return outcome
    except BudgetExceeded as exc:
        outcome.event("parsed", f"failed: {exc}")
        return outcome
    except (LLMUnavailable, psycopg.Error) as exc:
        outcome.event("parsed", f"failed: {exc}")
        return _basic(llm, outcome, f"parse failed: {exc}", today)
    outcome.constraints = constraints
    outcome.event("parsed", constraints.model_dump_json())

    # 2 and 3. resolve, retrieve and solve; a database failure here leaves nothing to plan with
    try:
        state = _resolve(outcome, repo, ensure_travel_times, chain_options)
        if state is None:
            return outcome
        missing = _resolve_named_places(state, constraints)
        if missing:
            outcome.event("retrieved", f"couldn't find named places: {', '.join(missing)}")
        _retrieve_and_solve(llm, outcome, state, request)
    except psycopg.Error as exc:
        return _basic(llm, outcome, f"database failed: {exc}", today)
    # A plan usually exists by now, so a database failure from here on only degrades it.
    try:
        _widen_and_relax(outcome, state)
    except psycopg.Error as exc:
        outcome.degrade(f"database failed while improving the plan: {exc}")
    if state.result is None:
        return _basic(llm, outcome, "no hotel found to plan around", today)
    assert state.solver_input is not None
    outcome.result = state.result
    outcome.names = state.names()
    outcome.reasons = state.solver_input.reasons
    if state.result.solver == "greedy":
        outcome.degrade("the routing solver gave up; the greedy scheduler planned the days")
    outcome.status = "planned" if state.result.status in ("optimal", "feasible") else "infeasible"
    outcome.event("solved", f"{state.result.status} via {state.result.solver}")

    # 4. explain
    outcome.explanation = _explain(llm, outcome, missing)
    outcome.event("rendered", f"{len(outcome.explanation)} characters")
    return outcome


def _resolve(
    outcome: TripOutcome,
    repo: PlaceRepository,
    ensure_travel_times: Callable[[Sequence[str]], object],
    chain_options: chain.ChainOptions,
) -> TripState | None:
    """The trip's state in its loaded city, or None (status unsupported_city) without one."""
    assert outcome.constraints is not None
    city = repo.city_slug(outcome.constraints.city)
    if city is None:
        outcome.status = "unsupported_city"
        outcome.event("parsed", f"no data for {outcome.constraints.city!r}")
        return None
    outcome.city = city
    return TripState(city, outcome.constraints, repo, ensure_travel_times, chain_options)


def _retrieve_and_solve(
    llm: ChatClient, outcome: TripOutcome, state: TripState, request: str
) -> None:
    """The agent loop, else a deterministic retrieval solved directly. Leaves state.result set."""
    try:
        outcome.loop = run_loop(
            llm, outcome.ledger, state, _agent_messages(request, state.constraints)
        )
        outcome.event(
            "retrieved",
            f"agent loop: {outcome.loop.stop_reason}, {len(outcome.loop.tool_calls)} tool calls",
        )
    except (LLMUnavailable, BudgetExceeded) as exc:
        outcome.degrade(f"agent loop failed: {exc}")
    if state.result is None:
        if outcome.mode == "full":
            outcome.degrade("the agent loop ended without a plan")
        outcome.event("degraded", "solving a deterministic retrieval instead")
        _fallback_retrieval(state, state.constraints)
        solve_itinerary(state, {})


def _widen_and_relax(outcome: TripOutcome, state: TripState) -> None:
    """Too few places to visit: one broad search and a re-solve, then degrade if still too few.
    Infeasible: relax the lowest-priority constraint that binds, re-solving after each step."""
    if relax.thin_pool(state):
        found = f"{relax.stop_count(state)} places to visit and {len(state.hotels)} hotels"
        outcome.event("retrieved", f"only {found}; widening the search")
        relax.widen_pool(state)
        solve_itinerary(state, {})
        if relax.thin_pool(state):
            found = f"{relax.stop_count(state)} places to visit and {len(state.hotels)} hotels"
            outcome.degrade(f"only {found} found, even searching widely")
    outcome.relaxed = relax.relax_until_feasible(
        state, lambda step: outcome.event("solved", f"relaxed: {step}")
    )


def _basic(llm: ChatClient, outcome: TripOutcome, reason: str, today: date) -> TripOutcome:
    """The last rung: one cheap-model call for a plain itinerary, under BASIC_NOTICE. If that call
    fails too, the outcome stays failed."""
    outcome.event("degraded", f"{reason}; writing a basic itinerary instead")
    outcome.failure_reason = reason  # what made it basic outranks anything that only degraded it
    # Nothing matched to the database survives: basic places are never linked to real ones.
    outcome.city, outcome.result, outcome.names, outcome.reasons = None, None, {}, {}
    try:
        result = llm.chat(
            model=get_settings().llm_model_cheap,
            messages=[
                {"role": "system", "content": prompts.load("basic").render(today=today)},
                {"role": "user", "content": outcome.request},
            ],
            purpose="basic",
            ledger=outcome.ledger,
            max_tokens=1200,
        )
    except (LLMUnavailable, BudgetExceeded) as exc:
        outcome.event("degraded", f"basic itinerary failed too: {exc}")
        return outcome
    if not result.content or not result.content.strip():
        outcome.event("degraded", "basic itinerary came back empty")
        return outcome
    outcome.status, outcome.mode = "planned", "basic"
    outcome.explanation = f"{BASIC_NOTICE}\n\n{result.content.strip()}"
    outcome.event("rendered", f"basic itinerary, {len(outcome.explanation)} characters")
    return outcome


def _resolve_named_places(state: TripState, c: TripConstraints) -> list[str]:
    missing = []
    for name in c.must_include:
        found = resolve_place(state.repo, state.city, name)
        if found is None:
            missing.append(name)
            continue
        state.add([found])
        state.must_include[found.id] = name
    for name in c.must_avoid:
        avoided = state.repo.find_by_name(state.city, name) or [
            h for h in [resolve_place(state.repo, state.city, name)] if h is not None
        ]
        state.avoid.update(h.id for h in avoided)
    return missing


def resolve_place(repo: PlaceRepository, city: str, name: str) -> PlaceHit | None:
    """The place a traveler means by a name: by spelling first ("Preservation Hall"), then by
    meaning for nicknames and abbreviations the spelling can't connect ("WWII Museum" -> "The
    National World War II Museum"). By meaning it must score MEANING_MIN and beat the runner-up
    by MEANING_MARGIN, so an invented name ("Museum of Imaginary Things") resolves to nothing
    rather than to the nearest real place. Thresholds are for the bge-base model (decision 2)."""
    by_spelling = repo.find_by_name(city, name, limit=1)
    if by_spelling:
        return by_spelling[0]
    hits = repo.search(PlaceQuery(city=city, text=name, limit=2, require_hours=False))
    if not hits or hits[0].similarity is None or hits[0].similarity < MEANING_MIN:
        return None
    runner_up = hits[1].similarity if len(hits) > 1 and hits[1].similarity is not None else 0.0
    return hits[0] if hits[0].similarity - runner_up >= MEANING_MARGIN else None


def _agent_messages(request: str, c: TripConstraints) -> list[dict[str, Any]]:
    facts = {
        "request": request,
        "dates": f"{c.start_date}, {c.nights} nights",
        "travelers": c.travelers,
        "budget_usd": None if c.budget_cents is None else c.budget_cents / 100,
        "interests": c.interests,
        "lodging_prefs": c.lodging_prefs,
        "day": f"{c.day_start:%H:%M}-{c.day_end:%H:%M}",
        "must_include": c.must_include,
        "must_avoid": c.must_avoid,
    }
    return [
        {"role": "system", "content": prompts.load("agent").render()},
        {"role": "user", "content": json.dumps(facts)},
    ]


def _fallback_retrieval(state: TripState, c: TripConstraints) -> None:
    per_interest = max(4, 3 * c.nights)
    for interest in c.interests or ["top sights"]:
        state.add(
            state.repo.search(
                PlaceQuery(
                    city=state.city,
                    text=interest,
                    categories=("attraction", "venue"),
                    limit=per_interest,
                )
            )
        )
    food = next((i for i in c.interests if any(w in i.lower() for w in FOOD_WORDS)), "local food")
    state.add(
        state.repo.search(
            PlaceQuery(city=state.city, text=food, categories=("restaurant",), limit=3 * c.nights)
        )
    )
    quiet = any("quiet" in p.lower() for p in c.lodging_prefs)
    state.add(
        state.repo.search(
            PlaceQuery(
                city=state.city,
                text=" ".join(c.lodging_prefs) or "hotel",
                categories=("hotel",),
                min_aspects=(("noise", 0.2),) if quiet else (),
                limit=6,
            )
        )
    )


def _explain(llm: ChatClient, outcome: TripOutcome, missing: list[str]) -> str:
    assert outcome.result is not None and outcome.constraints is not None
    plan = summarize(outcome.result, outcome.names)
    scheduled = {s.place_id for d in outcome.result.days for s in d.stops}
    facts = {
        "request": outcome.request,
        "plan": plan,
        "why_these_places": {
            outcome.names[pid]: list(outcome.reasons.get(pid, ())) for pid in scheduled
        },
        "named_places_not_found": missing,
        "relaxed_to_fit": outcome.relaxed,
        "prices_known": False,
    }
    try:
        result = llm.chat(
            model=get_settings().llm_model_primary,
            messages=[
                {"role": "system", "content": prompts.load("explain").render()},
                {"role": "user", "content": json.dumps(facts)},
            ],
            purpose="explain",
            ledger=outcome.ledger,
            max_tokens=700,
        )
        if result.content:
            return result.content.strip()
    except (LLMUnavailable, BudgetExceeded) as exc:
        outcome.event("degraded", f"explanation failed: {exc}")
    given_up = "".join(f" To make it fit, we {step}." for step in outcome.relaxed)
    if outcome.result.status in ("optimal", "feasible"):
        return (
            f"Your {outcome.constraints.nights}-night plan is ready: every stop fits its opening "
            "hours and the walking times between them are real. Prices for the stops are "
            f"unknown, so the budget covers the hotel only.{given_up}"
        )
    return f"No plan fits as asked: {outcome.result.binding_constraint}.{given_up}"
