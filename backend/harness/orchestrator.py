"""Stage sequencing: a plain-English request to a solved, explained itinerary (spec: Phase 6).

    parse -> resolve city and named places -> retrieve, verify and solve (agent loop) -> explain

Verification (backend/harness/verify.py) runs before every solve, on the stops not yet checked,
so the solver reads hours that include corroborated closures and changes. Each planned stop ends
up verified, flagged ("may be closed", "hours may have changed") or unverified.

Each stage records an event; the harness, not the stages, decides what happens when one fails:

- parse can't settle the request: status "clarify", with the question to ask
- the city isn't loaded: it is built on demand from live OpenStreetMap (decision 8,
  backend/harness/cities.py), with "building" events; an ambiguous or unknown name asks the
  traveler (status "clarify"); if the build fails, basic mode. Without a builder (tests, eval),
  status "unsupported_city"
- the agent loop fails or stops without a plan: a deterministic retrieval (one search per interest,
  food and lodging) is solved instead, and the trip is marked degraded
- too few places to visit: one broad search (backend/harness/relax.py), then degraded
- the plan is infeasible: relax the lowest-priority binding constraint and re-solve, reporting
  each step in the explanation; the plan stays full
- OSRM is down (or its breaker open): walking times are estimated from straight-line distance,
  the trip is degraded, and the explanation says the times are estimates
- verification can't check some planned stops (not configured, provider down or its breaker open,
  out of time, the trip's cap): those stops are unverified and the trip is degraded
- the budget is in another currency than the city's prices: prices are converted into it with the
  day's exchange rates (the trip records their date); with no usable rates, the plan is made
  without the budget and degraded (stage "currency")
- the explanation call fails: a plain template explanation, so the plan still goes out

Per-stage time budget: given the job's `time_budget_seconds`, the agent loop gets what is left
after holding back STAGE_RESERVE_SECONDS for the solve and the explanation (or is skipped for the
deterministic retrieval when nothing is left), and the explanation call is skipped for the
template when less than one LLM timeout remains. So a slow stage degrades the plan instead of the
job timeout failing the trip.

Every rung taken is recorded by stage in `fallbacks` (Fallback), for the fallback-rate metric
(eval/fallback_rate.py).

Basic mode (spec: degradation and fallback) is the last rung: one model call that writes a plain
itinerary from the raw request, with no retrieval, solving or verification, under a notice that
says so. It replaces the pipeline when
- the parse call exhausts the gateway's retries (and if the basic call fails too, the trip fails)
- the database fails while resolving, retrieving or solving
A solved plan is never swapped for a basic one: once there is a plan, later failures only degrade
it. A spent budget fails the trip rather than spending more.

Multi-city trips (decision 13, backend/harness/legs.py): a trip with several cities, or with
cities to suggest, is planned leg by leg through the same per-city steps as a one-city trip (which
is simply a trip with one leg, planned exactly as before).

Synchronous; backend/jobs runs it as a background job, streaming events through `on_event`.
"""

import json
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

import psycopg

from backend.config import get_settings
from backend.harness import prompts, relax
from backend.harness.cities import Ambiguous, Failed, Found, NotFound, OnDemandCities
from backend.harness.constraints import ClarificationNeeded, TripConstraints, parse_request
from backend.harness.loop import LoopResult, run_loop
from backend.harness.tools import TripState, solve_itinerary, summarize
from backend.harness.verify import StopCheck, VerifyStage
from backend.llm.gateway import BudgetExceeded, ChatClient, Ledger, LLMUnavailable
from backend.rates import RateTable
from backend.retrieval.candidates import LongLeg, TransitLookup, long_legs
from backend.retrieval.queries import PlaceHit, PlaceQuery
from backend.retrieval.repository import PlaceRepository
from backend.solvers import chain
from backend.solvers.itinerary import SolveOptions
from backend.solvers.models import Location, SolveResult
from backend.transfers.transit import TransitClient, TransitRoute

if TYPE_CHECKING:
    from backend.harness.legs import LegOutcome, PlannedTransfer

# "fanned_out": a multi-city trip handed to one job per leg (the worker); finish_trip ends it.
Status = Literal[
    "planned", "infeasible", "clarify", "suggest", "unsupported_city", "failed", "fanned_out"
]
Mode = Literal["full", "degraded", "basic"]
# Why walking times are estimates: OSRM failed (a degradation), or the city has no walking graph
# (built on demand: by design, labeled but not degraded).
WalkingEstimate = Literal["routing_unavailable", "no_route_data"]
# The stages that can fall back, one name per rung of the ladder.
Fallback = Literal[
    "agent",  # the agent loop failed, ran out of time or ended without a plan
    "retrieval",  # too few places even after widening the search
    "relaxed",  # an infeasible plan was relaxed until it fit
    "routing",  # the greedy scheduler stood in for the routing solver
    "travel_times",  # OSRM unavailable: estimated walking times
    "verification",  # some planned stops couldn't be checked live
    "currency",  # the budget couldn't be converted into the prices' currency
    "database",  # the database failed after a plan existed
    "explanation",  # template instead of the model's explanation
    "basic",  # basic mode
    "transfer",  # no transfer estimate between two legs: the arrival day kept its full window
    "leg_basic",  # one leg of a multi-city trip couldn't be planned: a basic itinerary for it
]

# Asked when a request says nothing about what the traveler likes (decision 13). It always starts
# the same way, so a trip asks it once: the answer, even "surprise me", is never asked again.
PREFERENCES_QUESTION_START = "What would you like to do"
PREFERENCE_OPTIONS: dict[str, list[str]] = {
    "activities": [
        "Live music",
        "Museums and history",
        "Art and galleries",
        "Food and drink",
        "Nightlife and bars",
        "Parks and outdoors",
        "Architecture and neighborhoods",
        "Shopping and markets",
        "Family-friendly",
    ],
    "food": [
        "Local specialties",
        "Seafood",
        "Vegetarian or vegan",
        "Fine dining",
        "Cheap eats",
        "Cafés and brunch",
        "Street food",
    ],
}


# Asked when the traveler wants nightlife but didn't say how much: not every trip goes out every
# night. And when they want a relaxed trip: which times of day to keep free.
NIGHTLIFE_QUESTION_START = "How many nights do you want to go out"
NIGHTLIFE_OPTIONS: dict[str, list[str]] = {
    "nights": ["One night", "Two nights", "Every night"],
    "until": ["10 pm", "11 pm", "Midnight", "1 am"],
}
FREE_TIME_QUESTION_START = "Any times of day you'd like to keep free"
FREE_TIME_OPTIONS: dict[str, list[str]] = {
    "free": ["Mornings", "Early afternoons", "Late afternoons", "Evenings", "No set times"],
}
NIGHTLIFE_WORDS = ("nightlife", "bar", "pub", "club", "cocktail", "going out", "night out")


def preferences_question(c: TripConstraints) -> str:
    where = " and ".join(leg.city for leg in c.legs) if c.legs else c.city
    return (
        f"{PREFERENCES_QUESTION_START} in {where}? Pick a few kinds of things to do, and any food"
        ' you love or want to avoid, or say "surprise me".'
    )


def wants_nightlife(c: TripConstraints) -> bool:
    return any(word in i.lower() for i in c.interests for word in NIGHTLIFE_WORDS)


def planning_question(
    c: TripConstraints, asked: Sequence[str]
) -> tuple[str, dict[str, list[str]]] | None:
    """What to ask before planning, in one question, with its quick answers; None: plan now. Each
    part is asked at most once a trip (`asked`: the trip's earlier questions), so any answer,
    even none, plans."""

    def unasked(start: str) -> bool:
        return not any(start in q for q in asked)

    parts: list[str] = []
    options: dict[str, list[str]] = {}
    if (
        not c.interests
        and not any(leg.must_include for leg in c.legs)
        and unasked(PREFERENCES_QUESTION_START)
    ):
        parts.append(preferences_question(c))
        options.update(PREFERENCE_OPTIONS)
    if wants_nightlife(c) and c.nightlife_nights is None and unasked(NIGHTLIFE_QUESTION_START):
        parts.append(
            f"{NIGHTLIFE_QUESTION_START} on this {c.nights}-night trip, and until when? Bars are"
            " planned from dinner on, about an hour and a half each."
        )
        options.update(NIGHTLIFE_OPTIONS)
    if c.pace == "relaxed" and not c.free_blocks and unasked(FREE_TIME_QUESTION_START):
        parts.append(f"{FREE_TIME_QUESTION_START}? Nothing will be planned then.")
        options.update(FREE_TIME_OPTIONS)
    if not parts:
        return None
    return " ".join(parts), options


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


@dataclass
class TripOutcome:
    request: str
    status: Status = "failed"
    mode: Mode = "full"
    failure_reason: str | None = None  # why the trip is degraded or basic: the first failure
    constraints: TripConstraints | None = None
    city: str | None = None  # the loaded city's slug, once resolved
    home_currency: str | None = None  # the traveler's (ISO 4217), when known
    city_built: bool = False  # this request built its city on demand (decision 8)
    fx_rate_date: date | None = None  # the exchange rates' date, if prices were converted
    walking_estimate: WalkingEstimate | None = None  # set when walking times are estimates
    question: str | None = None
    result: SolveResult | None = None
    names: dict[str, str] = field(default_factory=dict)
    reasons: dict[str, tuple[str, ...]] = field(default_factory=dict)
    checks: dict[str, StopCheck] = field(default_factory=dict)  # planned stop id -> verification
    explanation: str | None = None
    events: list[tuple[str, str]] = field(default_factory=list)  # (stage, what happened)
    ledger: Ledger = field(default_factory=Ledger)
    prompt_versions: dict[str, str] = field(default_factory=dict)
    loop: LoopResult | None = None
    relaxed: list[str] = field(default_factory=list)  # constraints given up to make the plan fit
    fallbacks: list[Fallback] = field(default_factory=list)  # each stage that fell back, once
    # Multi-city trips (decision 13): each leg's own outcome, the transfers between them, and the
    # cities suggested for open slots (status "suggest"). A one-city trip has one leg.
    legs: list["LegOutcome"] = field(default_factory=list)
    transfers: list["PlannedTransfer"] = field(default_factory=list)
    suggestions: list[Any] = field(default_factory=list)  # backend.suggestions.score.Suggestion
    # Called with each event as it happens, so a job can stream progress (Phase 7).
    on_event: Callable[[str, str], object] | None = field(default=None, repr=False)
    # Working state between stages, not part of the result.
    currency: str | None = field(default=None, repr=False)  # the resolved city's prices
    missing: list[str] = field(default_factory=list, repr=False)  # named places not found
    budget_left: Any = field(default=None, repr=False)  # the stages' _Budget
    hotel_id: str | None = None  # the plan's hotel
    use_agent: bool = field(default=True, repr=False)  # settings.planner_use_agent
    # Quick answers offered with a preferences question: {"activities": [...], "food": [...]}.
    question_options: dict[str, list[str]] | None = None
    # Stops reached by a walk over 15 minutes, by (day, stop id): the ride taken, or offered.
    long_legs: dict[tuple[date, str], LongLeg] = field(default_factory=dict)

    @property
    def walking_times(self) -> Literal["real", "estimated"] | None:
        """What the plan's walking times are; None without a solved plan (basic mode)."""
        if self.result is None:
            return None
        return "real" if self.walking_estimate is None else "estimated"

    def event(self, stage: str, detail: str) -> None:
        self.events.append((stage, detail))
        if self.on_event is not None:
            self.on_event(stage, detail)

    def fall_back(self, stage: Fallback) -> None:
        if stage not in self.fallbacks:
            self.fallbacks.append(stage)

    def degrade(self, reason: str, stage: Fallback) -> None:
        self.event("degraded", reason)
        self.fall_back(stage)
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
    time_budget_seconds: float | None = None,
    now: Callable[[], float] = clock.monotonic,
    verification: VerifyStage | None = None,
    home_currency: str | None = None,
    rates: RateTable | None = None,
    cities: OnDemandCities | None = None,
    card: dict[str, Any] | None = None,
    chosen: Sequence[Any] = (),
    suggest: Any = None,
    locate: Any = None,
    month_left_usd: float | None = None,
    on_legs: Callable[[int], object] | None = None,
    fan_out: Any = None,
    use_agent: bool | None = None,
    ask_preferences: bool = True,
    asked: Sequence[str] = (),
) -> TripOutcome:
    """`verification` None leaves the layer out entirely (stops are not verified, nothing is
    degraded for it): for tests and evaluation arms. The worker always passes one.

    Multi-city (decision 13, backend/harness/legs.py): `card` is the trip card's fields (they
    settle the cities, dates, travelers and budget), `chosen` the suggested cities the traveler
    accepted, `suggest(constraints, ledger)` suggests cities for open slots, and
    `locate(name, country)` finds a city in the catalogue without building it."""
    budget = _Budget(None if time_budget_seconds is None else now() + time_budget_seconds, now)
    outcome = TripOutcome(request, ledger=Ledger(cap_usd=max_cost_usd), on_event=on_event)
    outcome.use_agent = get_settings().planner_use_agent if use_agent is None else use_agent
    outcome.home_currency = home_currency
    outcome.prompt_versions = {
        n: prompts.load(n).id for n in ("parse", "agent", "explain", "basic")
    }

    # 1. parse (with a trip card, the card settles the cities, dates, travelers and budget)
    import backend.harness.legs as multi

    try:
        constraints: TripConstraints | None = parse_request(
            request, llm, outcome.ledger, today=today, cities=repo.city_names()
        )
    except ClarificationNeeded as unclear:
        if card is None:
            outcome.status, outcome.question = "clarify", unclear.question
            outcome.event("parsed", f"needs clarification: {unclear.question}")
            return outcome
        constraints = None  # the card has the essentials; its notes just weren't clear
    except BudgetExceeded as exc:
        outcome.event("parsed", f"failed: {exc}")
        return outcome
    except (LLMUnavailable, psycopg.Error) as exc:
        if card is None:
            outcome.event("parsed", f"failed: {exc}")
            return _basic(llm, outcome, f"parse failed: {exc}", today)
        constraints = None
    if card is not None:
        constraints = multi.from_card(card, constraints)
    assert constraints is not None
    if chosen:
        constraints = multi.with_chosen(constraints, chosen, locate)
    outcome.constraints = constraints
    outcome.event("parsed", constraints.model_dump_json())
    outcome.legs = [multi.LegOutcome.waiting(1, constraints)]
    # Ask once, with quick answers, rather than guess: what they like when they said nothing
    # (standard planning searches by interest, so without any it would only find "top sights"),
    # how many nights out when they want nightlife, and what to keep free on a relaxed trip.
    if ask_preferences and (question := planning_question(constraints, asked)) is not None:
        outcome.status = "clarify"
        outcome.question, outcome.question_options = question
        outcome.event("parsed", f"needs clarification: {outcome.question}")
        return outcome
    if constraints.multi_city:
        return multi.plan_legs(
            outcome,
            llm=llm,
            repo=repo,
            ensure_travel_times=ensure_travel_times,
            today=today,
            chain_options=chain_options,
            time_budget_seconds=time_budget_seconds,
            now=now,
            verification=verification,
            rates=rates,
            cities=cities,
            suggest=suggest,
            locate=locate,
            month_left_usd=month_left_usd,
            on_legs=on_legs,
            fan_out=fan_out,
        )
    plan_city(
        outcome,
        llm=llm,
        repo=repo,
        ensure_travel_times=ensure_travel_times,
        today=today,
        chain_options=chain_options,
        time_budget_seconds=time_budget_seconds,
        now=now,
        verification=verification,
        rates=rates,
        cities=cities,
        budget=budget,
    )
    if outcome.status in ("planned", "infeasible") and outcome.mode != "basic":
        # 4. explain
        outcome.explanation = _explain(llm, outcome, outcome.missing, outcome.budget_left)
        outcome.event("rendered", f"{len(outcome.explanation)} characters")
    multi.LegOutcome.fill_single(outcome)
    return outcome


def plan_city(
    outcome: TripOutcome,
    *,
    llm: ChatClient,
    repo: PlaceRepository,
    ensure_travel_times: Callable[[Sequence[str]], object],
    today: date,
    chain_options: chain.ChainOptions,
    time_budget_seconds: float | None,
    now: Callable[[], float],
    verification: VerifyStage | None,
    rates: RateTable | None,
    cities: OnDemandCities | None,
    budget: "_Budget",
    state: TripState | None = None,
) -> TripOutcome:
    """Stages 2 and 3 for one city (`outcome.constraints` already parsed): resolve the city (or
    use `state`, already resolved), retrieve, verify and solve, widen and relax, and settle the
    plan's mode and flags. The outcome's status ends planned or infeasible, or clarify, unsupported
    or basic as the ladder decides. A multi-city trip runs it once per leg."""
    constraints = outcome.constraints
    assert constraints is not None
    request = outcome.request
    outcome.budget_left = budget
    # 2 and 3. resolve, retrieve and solve; a database failure here leaves nothing to plan with
    try:
        if state is None:
            state = _resolve(outcome, repo, ensure_travel_times, chain_options, rates, cities)
        if state is None:
            return outcome
        if outcome.city_built:  # the build's minutes don't come out of the planning stages' time
            budget = _Budget(
                None if time_budget_seconds is None else now() + time_budget_seconds, now
            )
            outcome.budget_left = budget
        if verification is not None:
            stage = verification
            reserve = get_settings().stage_reserve_seconds
            state.before_solve = lambda s: stage.before_solve(
                s, outcome.ledger, max(0.0, budget.left() - reserve), outcome.event
            )
        missing = _resolve_named_places(state, constraints)
        outcome.missing = missing
        if missing:
            outcome.event("retrieved", f"couldn't find named places: {', '.join(missing)}")
        _retrieve_and_solve(llm, outcome, state, request, budget)
    except _CityUnavailable as exc:
        return _basic(llm, outcome, str(exc), today)
    except psycopg.Error as exc:
        return _basic(llm, outcome, f"database failed: {exc}", today)
    # A plan usually exists by now, so a database failure from here on only degrades it.
    try:
        _widen_and_relax(outcome, state)
    except psycopg.Error as exc:
        outcome.degrade(f"database failed while improving the plan: {exc}", "database")
    if state.result is None:
        return _basic(llm, outcome, "no hotel found to plan around", today)
    assert state.solver_input is not None
    outcome.result = state.result
    outcome.names = state.names()
    outcome.reasons = state.solver_input.reasons
    if state.result.solver == "greedy":
        outcome.degrade(
            "the routing solver gave up; the greedy scheduler planned the days", "routing"
        )
    spend = state.constraints.budget
    if spend is not None and state.applicable_budget() is None:
        outcome.degrade(
            f"the budget is in {spend.currency} but prices here are in {state.currency}, and"
            " there are no exchange rates to convert it, so the plan ignores the budget",
            "currency",
        )
    elif spend is not None and spend.currency != state.currency and state.rates is not None:
        outcome.fx_rate_date = state.rates.rate_date
        outcome.event(
            "solved",
            f"prices converted from {state.currency} into {spend.currency}"
            f" at {state.rates.rate_date} rates",
        )
    if state.solver_input.travel_estimated:
        outcome.degrade(
            "the routing service is unavailable; walking times are estimated from distance",
            "travel_times",
        )
        outcome.walking_estimate = "routing_unavailable"
    elif state.solver_input.travel_unrouted:
        outcome.walking_estimate = "no_route_data"
        outcome.event(
            "solved", "walking times are estimated from distance: no walking routes for this city"
        )
    planned = {s.place_id for d in state.result.days for s in d.stops}
    outcome.long_legs = long_legs(
        state.solver_input, state.result, _transit(state.repo, state.city)
    )
    if verification is not None:
        outcome.checks = verification.stop_checks(planned)
        if (reason := verification.degraded_reason(planned)) is not None:
            outcome.degrade(reason, "verification")
    assumed = planned & state.solver_input.hours_assumed
    for pid in assumed:  # a stronger flag (may be closed) stands
        check = outcome.checks.get(pid, StopCheck(checked=False))
        if check.flag is None:
            outcome.checks[pid] = replace(check, verified=False, flag="hours_unconfirmed")
    if assumed:
        outcome.event(
            "solved", f"{len(assumed)} stops planned at typical hours: no opening hours found"
        )
    outcome.status = "planned" if state.result.status in ("optimal", "feasible") else "infeasible"
    outcome.event("solved", f"{state.result.status} via {state.result.solver}")
    outcome.hotel_id = state.result.hotel_id
    return outcome


@dataclass(frozen=True)
class _Budget:
    """The trip's time budget, split between stages. No deadline means no budget."""

    deadline: float | None
    now: Callable[[], float]

    def left(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - self.now()

    def agent_seconds(self) -> float:
        """The agent loop's wall clock: its own cap, or less to keep the reserve. 0: skip it."""
        settings = get_settings()
        spare = self.left() - settings.stage_reserve_seconds
        return max(0.0, min(settings.agent_wall_clock_seconds, spare))

    def room_for_a_call(self) -> bool:
        return self.left() >= get_settings().llm_timeout_seconds


def _transit_client() -> TransitClient | None:
    url = get_settings().transit_service_url
    return TransitClient(url) if url else None


def _ask_for_transit(repo: PlaceRepository, city: str) -> None:
    """Have the transit service gather the city's timetables while the trip plans (best-effort:
    a city that isn't ready yet gets taxi estimates this time)."""
    client = _transit_client()
    if client is None:
        return
    try:
        info = repo.city_info(city)
    except (psycopg.Error, LookupError, ValueError):
        return
    if info.lat is not None and info.lon is not None:
        client.ensure(city, info.lat, info.lon)


def _transit(repo: PlaceRepository, city: str) -> TransitLookup | None:
    """Public transport routes in the city, in its local time; None without the service."""
    client = _transit_client()
    if client is None:
        return None
    try:
        zone = ZoneInfo(repo.city_info(city).timezone)
    except (psycopg.Error, LookupError, ValueError):
        return None

    def lookup(a: Location, b: Location, day: date, arrive: int) -> tuple[TransitRoute, int] | None:
        by = datetime.combine(day, time(arrive // 60 % 24, arrive % 60), zone)
        route = client.route(city, (a.lat, a.lon), (b.lat, b.lon), by)
        if route is None:
            return None
        leave = route.leave_at.astimezone(zone)
        if leave.date() != day:
            return None  # leaves the day before: not a sensible suggestion
        return replace(route, leave_at=leave), leave.hour * 60 + leave.minute

    return lookup


def _resolve(
    outcome: TripOutcome,
    repo: PlaceRepository,
    ensure_travel_times: Callable[[Sequence[str]], object],
    chain_options: chain.ChainOptions,
    rates: RateTable | None = None,
    cities: OnDemandCities | None = None,
) -> TripState | None:
    """The trip's state in its city, built on demand if need be. None when the traveler must be
    asked (status clarify) or there's no builder (unsupported_city); _CityUnavailable when a
    build failed."""
    assert outcome.constraints is not None
    name = outcome.constraints.city
    region, country = outcome.constraints.region, outcome.constraints.country
    named = repo.city_slug(name, country)
    # With a region, the name alone isn't enough ("Portland, Maine" when Oregon's is loaded).
    city = None if region and cities is not None else named
    if city is None and cities is None:
        outcome.status = "unsupported_city"
        outcome.event("parsed", f"no data for {name!r}")
        return None
    if city is None:
        assert cities is not None
        outcome.event("building", f"looking up {name!r}")
        resolved = cities.resolve(
            name,
            country=country,
            region=region,
            deadline_seconds=get_settings().on_demand_build_seconds,
        )
        if named is not None and isinstance(resolved, Failed | NotFound):
            resolved = Found(named, built=False, counts={})  # the lookup is down; it's loaded
        if isinstance(resolved, Ambiguous | NotFound):
            outcome.status, outcome.question = "clarify", resolved.question
            outcome.event("parsed", f"needs clarification: {resolved.question}")
            return None
        if isinstance(resolved, Failed):
            outcome.event("building", resolved.reason)
            raise _CityUnavailable(resolved.reason)
        assert isinstance(resolved, Found)
        city, outcome.city_built = resolved.slug, resolved.built
        if resolved.built:
            found = ", ".join(f"{v} {k}" for k, v in resolved.counts.items() if k in COUNTED)
            detail = f": {found}" if found else ""
            outcome.event("building", f"built {city} from {resolved.source}{detail}")
        else:
            outcome.event("building", f"{name!r} is {city}")
    outcome.city = city
    _ask_for_transit(repo, city)
    currency = repo.city_currency(city)
    # A budget stated without a currency is in the traveler's own, else the destination's.
    outcome.constraints = outcome.constraints.with_budget_currency(
        outcome.home_currency or currency
    )
    return TripState(
        city,
        outcome.constraints,
        repo,
        ensure_travel_times,
        chain_options,
        currency=currency,
        rates=rates,
    )


def _retrieve_and_solve(
    llm: ChatClient, outcome: TripOutcome, state: TripState, request: str, budget: _Budget
) -> None:
    """The agent loop, else a deterministic retrieval solved directly. Leaves state.result set
    unless there was nothing to solve with. With use_agent off, the deterministic retrieval is the
    plan, not a fallback (decision 13, finding 1)."""
    if not outcome.use_agent:
        outcome.event("retrieved", "one search per interest, plus food and lodging")
        _fallback_retrieval(state, state.constraints)
        solve_itinerary(state, {})
        return
    agent_seconds = budget.agent_seconds()
    if agent_seconds <= 0:
        outcome.degrade("no time left for the agent loop", "agent")
    else:
        try:
            outcome.loop = run_loop(
                llm,
                outcome.ledger,
                state,
                _agent_messages(request, state.constraints),
                wall_clock_seconds=agent_seconds,
                now=budget.now,
            )
            outcome.event(
                "retrieved",
                f"agent loop: {outcome.loop.stop_reason},"
                f" {len(outcome.loop.tool_calls)} tool calls",
            )
        except (LLMUnavailable, BudgetExceeded) as exc:
            outcome.degrade(f"agent loop failed: {exc}", "agent")
    if state.result is None:
        if outcome.mode == "full":
            outcome.degrade("the agent loop ended without a plan", "agent")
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
            outcome.degrade(f"only {found} found, even searching widely", "retrieval")
    outcome.relaxed = relax.relax_until_feasible(
        state, lambda step: outcome.event("solved", f"relaxed: {step}")
    )
    if outcome.relaxed:
        outcome.fall_back("relaxed")


def _basic(llm: ChatClient, outcome: TripOutcome, reason: str, today: date) -> TripOutcome:
    """The last rung: one cheap-model call for a plain itinerary, under BASIC_NOTICE. If that call
    fails too, the outcome stays failed."""
    outcome.event("degraded", f"{reason}; writing a basic itinerary instead")
    outcome.fall_back("basic")
    outcome.failure_reason = reason  # what made it basic outranks anything that only degraded it
    # Nothing matched to the database survives: basic places are never linked to real ones.
    outcome.city, outcome.result, outcome.names, outcome.reasons = None, None, {}, {}
    outcome.transfers = []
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


class _CityUnavailable(Exception):
    """The trip's city couldn't be built on demand."""


COUNTED = ("places", "with_hours")  # build counts worth an event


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
        "budget": None if c.budget is None else str(c.budget),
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
    # Restaurants ranked by every interest, so a cuisine the traveler named (in whatever words)
    # leads, with no list of regional dishes to keep up to date.
    food = ", ".join([*c.interests, "local food"])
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


def _explain(llm: ChatClient, outcome: TripOutcome, missing: list[str], budget: _Budget) -> str:
    assert outcome.result is not None and outcome.constraints is not None
    plan = summarize(outcome.result, outcome.names)
    scheduled = {s.place_id for d in outcome.result.days for s in d.stops}
    estimated = outcome.walking_estimate
    facts = {
        "request": outcome.request,
        "plan": plan,
        "why_these_places": {
            outcome.names[pid]: list(outcome.reasons.get(pid, ())) for pid in scheduled
        },
        "named_places_not_found": missing,
        "relaxed_to_fit": outcome.relaxed,
        "walking_times": "estimated" if estimated else "real",
        "walking_times_why": estimated,
        "prices_known": False,
        "budget_applied": "currency" not in outcome.fallbacks,
        "prices_converted_at_rates_of": None
        if outcome.fx_rate_date is None
        else str(outcome.fx_rate_date),
        "live_checks": _live_checks(outcome),
        "getting_around": getting_around(outcome),
    }
    if not budget.room_for_a_call():
        outcome.event("degraded", f"explanation skipped: {budget.left():.0f}s left")
        outcome.fall_back("explanation")
    else:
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
        outcome.fall_back("explanation")
    given_up = "".join(f" To make it fit, we {step}." for step in outcome.relaxed)
    if outcome.result.status in ("optimal", "feasible"):
        walking = {
            None: "the walking times between them are real",
            "routing_unavailable": "the walking times between them are rough estimates, as the"
            " routing service was unavailable",
            "no_route_data": "the walking times between them are rough estimates from distance,"
            " as we don't have walking routes for this city yet",
        }[estimated]
        checks = _live_checks(outcome)
        flagged = [*checks["may_be_closed"], *checks["hours_may_have_changed"]]
        warnings = (
            f" Some sources suggest these may be closed or have new hours, so check before you"
            f" go: {', '.join(flagged)}."
            if flagged
            else ""
        )
        if checks["hours_unconfirmed"]:
            warnings += (
                " We couldn't find opening hours for these, so they're planned at hours typical"
                f" for their kind of place; check before you go: "
                f"{', '.join(checks['hours_unconfirmed'])}."
            )
        if checks["not_checked"]:
            warnings += (
                f" We couldn't check these stops' hours live: {', '.join(checks['not_checked'])}."
            )
        budget_note = (
            "Your budget is in a different currency from the prices here and couldn't be"
            " converted, so the plan doesn't take it into account."
            if "currency" in outcome.fallbacks
            else "Prices for the stops are unknown, so the budget covers the hotel only."
        )
        return (
            f"Your {outcome.constraints.nights}-night plan is ready: every stop fits its"
            f"{' known' if checks['hours_unconfirmed'] else ''} opening hours and {walking}."
            f"{_getting_around_note(getting_around(outcome))} {budget_note}{warnings}{given_up}"
        )
    return f"No plan fits as asked: {outcome.result.binding_constraint}.{given_up}"


def getting_around(outcome: TripOutcome) -> dict[str, Any]:
    """How the plan gets to stops beyond a 15-minute walk, by name, for the explanation: rides and
    public transport it takes, and long walks it offers them for. Their times and fares are
    estimates."""
    paying = bool(outcome.constraints and outcome.constraints.rides)
    by_ride: list[str] = []
    by_transit: list[dict[str, str]] = []
    long_walks: list[str] = []
    for (_, pid), leg in sorted(outcome.long_legs.items()):
        name = outcome.names.get(pid, pid)
        if leg.mode == "ride":
            by_ride.append(name)
        elif leg.mode == "transit" and leg.transit is not None:
            by_transit.append({"to": name, "lines": leg.transit.summary})
        else:
            long_walks.append(name)
    return {
        "pays_for_rides_and_transit": paying,
        "by_ride": by_ride,
        "by_transit": by_transit,
        "long_walks_with_other_options": long_walks,
    }


def _getting_around_note(g: dict[str, Any]) -> str:
    """The template's sentence about rides and transit; empty when every leg is a short walk."""
    taken = [*(f"a taxi to {n}" for n in g["by_ride"]),
             *(f"{t['lines']} to {t['to']}" for t in g["by_transit"])]  # fmt: skip
    note = ""
    if taken:
        note += f" Longer hops use {', '.join(taken)}; their times and fares are estimates."
    if g["long_walks_with_other_options"]:
        note += (
            " Walks over 15 minutes show a public transport or taxi option you can take instead."
        )
    return note


def _live_checks(outcome: TripOutcome) -> dict[str, list[str]]:
    """The planned stops by what live verification found, by name."""
    checks: dict[str, list[str]] = {
        "verified": [],
        "may_be_closed": [],
        "hours_may_have_changed": [],
        "hours_unconfirmed": [],
        "not_checked": [],
    }
    for pid, check in sorted(outcome.checks.items(), key=lambda kv: outcome.names.get(kv[0], "")):
        name = outcome.names.get(pid, pid)
        if check.flag is not None:
            checks[check.flag].append(name)
        elif check.verified:
            checks["verified"].append(name)
        elif not check.checked:
            checks["not_checked"].append(name)
    return checks
