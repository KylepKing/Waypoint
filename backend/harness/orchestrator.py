"""Stage sequencing: a plain-English request to a solved, explained itinerary (spec: Phase 6).

    parse -> resolve city and named places -> retrieve and solve (agent loop) -> explain

Each stage records an event; the harness, not the stages, decides what happens when one fails:

- parse can't settle the request: status "clarify", with the question to ask
- the city isn't loaded: status "unsupported_city" (DECISIONS.md decision 8 will build it instead)
- the agent loop fails or stops without a plan: a deterministic retrieval (one search per interest,
  food and lodging) is solved instead, and the trip is marked degraded
- the explanation call fails: a plain template explanation, so the plan still goes out

Synchronous; backend/jobs runs it as a background job, streaming events through `on_event`.
"""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from backend.config import get_settings
from backend.harness import prompts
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
Mode = Literal["full", "degraded"]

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
    # Called with each event as it happens, so a job can stream progress (Phase 7).
    on_event: Callable[[str, str], object] | None = field(default=None, repr=False)

    def event(self, stage: str, detail: str) -> None:
        self.events.append((stage, detail))
        if self.on_event is not None:
            self.on_event(stage, detail)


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
    outcome.prompt_versions = {n: prompts.load(n).id for n in ("parse", "agent", "explain")}

    # 1. parse
    try:
        constraints = parse_request(
            request, llm, outcome.ledger, today=today, cities=repo.city_names()
        )
    except ClarificationNeeded as asked:
        outcome.status, outcome.question = "clarify", asked.question
        outcome.event("parsed", f"needs clarification: {asked.question}")
        return outcome
    except (LLMUnavailable, BudgetExceeded) as exc:
        outcome.event("parsed", f"failed: {exc}")
        return outcome
    outcome.constraints = constraints
    outcome.event("parsed", constraints.model_dump_json())

    # 2. resolve the city and the places named in the request
    city = repo.city_slug(constraints.city)
    if city is None:
        outcome.status = "unsupported_city"
        outcome.event("parsed", f"no data for {constraints.city!r}")
        return outcome
    outcome.city = city
    state = TripState(city, constraints, repo, ensure_travel_times, chain_options)
    missing = _resolve_named_places(state, constraints)
    if missing:
        outcome.event("retrieved", f"couldn't find named places: {', '.join(missing)}")

    # 3. retrieve and solve: the agent loop, else a deterministic fallback
    try:
        outcome.loop = run_loop(llm, outcome.ledger, state, _agent_messages(request, constraints))
        outcome.event(
            "retrieved",
            f"agent loop: {outcome.loop.stop_reason}, {len(outcome.loop.tool_calls)} tool calls",
        )
    except (LLMUnavailable, BudgetExceeded) as exc:
        outcome.event("degraded", f"agent loop failed: {exc}")
    if state.result is None:
        outcome.mode = "degraded"
        outcome.event("degraded", "solving a deterministic retrieval instead")
        _fallback_retrieval(state, constraints)
        solve_itinerary(state, {})
    assert state.result is not None and state.solver_input is not None
    outcome.result = state.result
    outcome.names = state.names()
    outcome.reasons = state.solver_input.reasons
    if state.result.solver == "greedy":
        outcome.mode = "degraded"
    outcome.status = "planned" if state.result.status in ("optimal", "feasible") else "infeasible"
    outcome.event("solved", f"{state.result.status} via {state.result.solver}")

    # 4. explain
    outcome.explanation = _explain(llm, outcome, missing)
    outcome.event("rendered", f"{len(outcome.explanation)} characters")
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
    if outcome.result.status in ("optimal", "feasible"):
        return (
            f"Your {outcome.constraints.nights}-night plan is ready: every stop fits its opening "
            "hours and the walking times between them are real. Prices for the stops are "
            "unknown, so the budget covers the hotel only."
        )
    return f"No plan fits as asked: {outcome.result.binding_constraint}."
