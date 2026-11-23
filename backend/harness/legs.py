"""Multi-city trips (decision 13; docs/multi-city-plan.md, part A).

A trip is an ordered list of legs, one city each. A one-city trip is one leg and never comes here:
the orchestrator plans it exactly as before. A trip with several cities, or with cities still to
suggest, is planned here:

    open slots?  -> suggest cities (no city is built) and stop with status "suggest"
    resolve      -> each leg's city, built on demand when it isn't loaded
    transfers    -> an estimate between each pair of legs (backend/transfers), which shortens the
                    arrival day: it starts once the traveler reaches the hotel
    budget       -> the transfers come off the total; the rest is shared out by nights, leg by leg,
                    carrying what a leg doesn't spend into the next (decision 10, answer 3)
    plan         -> each leg through the one-city steps (orchestrator.plan_city), on its own dates,
                    window, budget share and verification round
    join         -> one plan: every leg's days in order, the worst leg's mode, every fallback
    explain      -> one note for the whole trip (prompt explain_trip)

A leg that can't be planned (its city couldn't be built, the database failed) gets a basic
itinerary for its own days, and the rest of the trip is still fully planned (fallback "leg_basic").
The legs run one after another in the job; the job's time limit grows with the number of legs.
"""

import dataclasses
import itertools
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import psycopg

from backend.config import get_settings
from backend.harness import orchestrator as core
from backend.harness import prompts
from backend.harness.cities import OnDemandCities
from backend.harness.constraints import LegRequest, OpenSlots, TripConstraints
from backend.harness.tools import TripState, summarize
from backend.harness.verify import VerifyStage
from backend.llm.gateway import BudgetExceeded, ChatClient, LLMUnavailable
from backend.money import Money
from backend.rates import RateTable
from backend.retrieval.repository import CatalogPoint, PlaceRepository
from backend.solvers import chain
from backend.solvers.models import DroppedStop, PlannedDay, SolveResult, SolveStatus
from backend.transfers.estimate import Point, TransferEstimate, estimate

ARRIVAL_BUFFER = timedelta(minutes=60)  # station to hotel, and checking in
Mode = Literal["full", "degraded", "basic"]


@dataclass
class LegOutcome:
    """One leg as planned: its city, dates, budget share and how it went."""

    sequence: int
    name: str  # the city as asked
    start_date: date
    nights: int
    city: str | None = None  # the loaded city's slug, once resolved
    budget: Money | None = None  # its share of the trip budget
    mode: Mode = "full"
    walking_times: Literal["real", "estimated"] | None = None
    fallbacks: list[str] = field(default_factory=list)
    note: str | None = None  # a basic itinerary, when the leg fell back
    hotel_id: str | None = None

    @classmethod
    def waiting(cls, sequence: int, c: TripConstraints) -> "LegOutcome":
        leg = c.legs[sequence - 1]
        return cls(sequence, leg.city, c.start_date, leg.nights or c.nights)

    @staticmethod
    def fill_single(outcome: core.TripOutcome) -> None:
        """A one-city trip's single leg, from its outcome."""
        c = outcome.constraints
        if c is None:
            outcome.legs = []
            return
        outcome.legs = [
            LegOutcome(
                1,
                c.city,
                c.start_date,
                c.nights,
                city=outcome.city,
                budget=c.budget,
                mode=outcome.mode,
                walking_times=outcome.walking_times,
                fallbacks=list(outcome.fallbacks),
                note=None,
                hotel_id=outcome.hotel_id,
            )
        ]


@dataclass(frozen=True)
class PlannedTransfer:
    """Getting from one leg's city to the next, on the next leg's first day. An estimate."""

    from_sequence: int
    to_sequence: int
    date: date
    estimate: TransferEstimate
    price: Money | None  # per traveler, in the budget's currency when it could be converted
    from_name: str
    to_name: str


# --- the trip card and chosen suggestions ---------------------------------------------------------


def from_card(card: dict[str, Any], parsed: TripConstraints | None) -> TripConstraints:
    """Constraints from the trip card (decision 13). The card settles the cities, dates,
    travelers and budget; the parse of its notes adds interests, named places, lodging wishes and
    the day window. `parsed` None: the notes said nothing usable."""
    travelers = int(card.get("travelers") or 1)
    amount = card.get("budget_amount")
    if amount is not None and card.get("budget_per") == "person":
        amount = float(amount) * travelers
    parsed_legs = {} if parsed is None else {_key(leg.city): leg for leg in parsed.legs}
    legs = []
    for i, city in enumerate(card["cities"]):
        said = parsed_legs.get(_key(city["name"]))
        if said is None and i == 0 and parsed is not None and len(parsed.legs) == 1:
            said = parsed.legs[0]  # the notes named places without naming a city
        legs.append(
            LegRequest(
                city=city["name"],
                region=city.get("region"),
                country=card["country"],
                nights=city.get("nights"),
                must_include=[] if said is None else said.must_include,
                must_avoid=[] if said is None else said.must_avoid,
                geonames_id=city.get("geonames_id"),
            )
        )
    more = card.get("suggest_more")
    interests = list(card.get("interests") or [])
    for interest in [] if parsed is None else parsed.interests:
        if interest.lower() not in {i.lower() for i in interests}:
            interests.append(interest)
    base = (
        {}
        if parsed is None
        else parsed.model_dump(include={"lodging_prefs", "day_start", "day_end"})
    )
    return TripConstraints(
        city=legs[0].city,
        region=legs[0].region,
        country=card["country"],
        start_date=date.fromisoformat(str(card["start_date"])),
        nights=int(card["nights"]),
        travelers=travelers,
        budget_amount=None if amount is None else amount,
        budget_currency=(card.get("budget_currency") or None) if amount is not None else None,
        interests=interests,
        must_include=legs[0].must_include,
        must_avoid=legs[0].must_avoid,
        legs=legs,
        open_slots=None if not more else OpenSlots(min=more["min"], max=more["max"]),
        **base,
    )


def with_chosen(
    c: TripConstraints,
    chosen: Sequence[dict[str, Any]],
    locate: Callable[[str, str | None], CatalogPoint | None] | None,
) -> TripConstraints:
    """The trip with the suggested cities the traveler accepted added as legs, in the order that
    keeps travel shortest (the first city stays first), and no open slots left."""
    added = [
        LegRequest(
            city=item["name"],
            region=item.get("region"),
            country=item.get("country") or c.country,
            nights=item.get("nights"),
            geonames_id=item.get("geonames_id"),
        )
        for item in chosen
    ]
    legs = [*c.legs, *added]
    if sum(leg.nights or 0 for leg in legs) > c.nights:  # suggested nights don't fit: share out
        legs = [*c.legs, *(leg.model_copy(update={"nights": None}) for leg in added)]
    legs = _shortest_order(legs, c.country, locate)
    return _revalidated(c, legs=legs, open_slots=None)


def _revalidated(c: TripConstraints, **changes: Any) -> TripConstraints:
    """`c` with `changes`, checked again (legs' nights against the trip's)."""
    data = c.model_dump()
    data.update(
        {k: [v.model_dump() for v in val] if k == "legs" else val for k, val in changes.items()}
    )
    return TripConstraints.model_validate(data)


def _shortest_order(
    legs: list[LegRequest],
    country: str | None,
    locate: Callable[[str, str | None], CatalogPoint | None] | None,
) -> list[LegRequest]:
    """The first leg, then the others in the order with the least straight-line travel. Up to 5
    legs, so every order is tried (24 at most). Legs that can't be located keep their place."""
    if locate is None or len(legs) <= 2:
        return legs
    points = [locate(leg.city, leg.country or country) for leg in legs]
    located = [p for p in points if p is not None]
    if len(located) != len(points):
        return legs
    first, rest = 0, list(range(1, len(legs)))

    def length(order: Sequence[int]) -> float:
        route = [first, *order]
        return sum(_km(located[a], located[b]) for a, b in itertools.pairwise(route))

    best = min(itertools.permutations(rest), key=length)
    return [legs[first], *(legs[i] for i in best)]


def _km(a: CatalogPoint, b: CatalogPoint) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(h))


def _key(name: str) -> str:
    return " ".join(name.lower().split())


# --- planning the legs ----------------------------------------------------------------------------


def plan_legs(
    outcome: core.TripOutcome,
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
    suggest: Callable[[TripConstraints, Any], list[Any]] | None,
    locate: Callable[[str, str | None], CatalogPoint | None] | None,
    month_left_usd: float | None = None,
    on_legs: Callable[[int], object] | None = None,
) -> core.TripOutcome:
    c = outcome.constraints
    assert c is not None
    _raise_cap(outcome, len(c.legs) + (c.open_slots.max if c.open_slots else 0), month_left_usd)
    outcome.prompt_versions["explain_trip"] = prompts.load("explain_trip").id

    # Open slots: suggest cities and stop for the traveler's choice. Nothing is built.
    if c.open_slots is not None:
        suggestions: list[Any] = []
        if suggest is not None:
            try:
                suggestions = list(suggest(c, outcome.ledger))
            except (LLMUnavailable, BudgetExceeded, psycopg.Error, OSError, ValueError) as exc:
                outcome.event("suggested", f"couldn't suggest cities: {exc}")
        if suggestions:
            outcome.status, outcome.suggestions = "suggest", suggestions
            outcome.legs = [LegOutcome.waiting(i + 1, c) for i in range(len(c.legs))]
            outcome.event("suggested", f"{len(suggestions)} cities suggested")
            return outcome
        outcome.event("suggested", "no cities to suggest; planning the cities named")
        c = _revalidated(c, open_slots=None)
        outcome.constraints = c
        if not c.multi_city:  # one named city left: the one-city path
            return _plan_one_city(
                outcome,
                llm,
                repo,
                ensure_travel_times,
                today,
                chain_options,
                time_budget_seconds,
                now,
                verification,
                rates,
                cities,
            )

    nights = c.leg_nights()
    if on_legs is not None:  # the job's time limit grows with the legs
        on_legs(len(c.legs))
    starts = [c.start_date + timedelta(days=sum(nights[:i])) for i in range(len(nights))]
    subs: list[core.TripOutcome] = []
    states: list[TripState | None] = []
    legs: list[LegOutcome] = []

    # Resolve every city first: transfers need where they are.
    for i, leg in enumerate(c.legs):
        sub = _sub_outcome(outcome, leg, starts[i], nights[i], c)
        leg_out = LegOutcome(i + 1, leg.city, starts[i], nights[i])
        state = None
        try:
            state = core._resolve(sub, repo, ensure_travel_times, chain_options, rates, cities)
        except core._CityUnavailable as exc:
            leg_out.fallbacks.append("leg_basic")
            sub.failure_reason = str(exc)
        except psycopg.Error as exc:
            leg_out.fallbacks.append("leg_basic")
            sub.failure_reason = f"database failed: {exc}"
        if sub.status == "clarify":  # which Springfield? ask before planning anything
            outcome.status, outcome.question = "clarify", sub.question
            outcome.legs = [LegOutcome.waiting(j + 1, c) for j in range(len(c.legs))]
            return outcome
        if sub.status == "unsupported_city" and cities is None:
            leg_out.fallbacks.append("leg_basic")
            sub.failure_reason = f"no data for {leg.city!r}"
        leg_out.city = sub.city
        subs.append(sub)
        states.append(state)
        legs.append(leg_out)
        outcome.city_built = outcome.city_built or sub.city_built

    # The budget's currency: the traveler's own, else the first loaded city's.
    first_currency = next((s.currency for s in states if s is not None and s.currency), None)
    c = c.with_budget_currency(outcome.home_currency or first_currency or "USD")
    outcome.constraints = c

    # Transfers, and the arrival day's later start.
    windows: list[dict[date, tuple[time, time]]] = [{} for _ in legs]
    for i in range(1, len(legs)):
        planned = _transfer(
            outcome, repo, locate, c, subs[i - 1], subs[i], legs[i - 1], legs[i], rates
        )
        if planned is None:
            outcome.fall_back("transfer")
            legs[i].fallbacks.append("transfer")
            continue
        outcome.transfers.append(planned)
        windows[i][legs[i].start_date] = _arrival_window(planned.estimate, c)

    # The budget: transfers first, then shared out by nights, carrying what's left over.
    remaining = None if c.budget is None else c.budget.minor
    if remaining is not None:
        for t in outcome.transfers:
            if t.price is not None and t.price.currency == c.budget.currency:  # type: ignore[union-attr]
                remaining -= t.price.minor * c.travelers
        remaining = max(0, remaining)
    nights_left = sum(nights)

    for i, (sub, state) in enumerate(zip(subs, states, strict=True)):
        out = legs[i]
        share = None
        if remaining is not None and c.budget is not None:
            share = Money(remaining * out.nights // max(1, nights_left), c.budget.currency)
        out.budget = share
        nights_left -= out.nights
        if state is None:
            _leg_basic(llm, sub, out, today)
            continue
        sub.constraints = c.for_leg(c.legs[i], out.start_date, out.nights, share)
        state.constraints = sub.constraints
        state.day_windows = windows[i]
        leg_budget = core._Budget(
            None if time_budget_seconds is None else now() + time_budget_seconds, now
        )
        core.plan_city(
            sub,
            llm=llm,
            repo=repo,
            ensure_travel_times=ensure_travel_times,
            today=today,
            chain_options=chain_options,
            time_budget_seconds=time_budget_seconds,
            now=now,
            verification=_fresh(verification),
            rates=rates,
            cities=cities,
            budget=leg_budget,
            state=state,
        )
        if sub.result is None or sub.mode == "basic":
            out.fallbacks.append("leg_basic")
            sub.result = None
            _leg_basic(llm, sub, out, today, already=sub.explanation)
            continue
        out.mode = sub.mode
        out.walking_times = sub.walking_times
        out.hotel_id = sub.hotel_id
        out.fallbacks.extend(f for f in sub.fallbacks if f not in out.fallbacks)
        if remaining is not None and share is not None:
            # A known saving carries into the next leg; with prices unknown (OSM rarely has
            # them, so the plan's cost is 0) the leg keeps its whole share, or the next leg
            # would get it all.
            spent = sub.result.cost_minor if "currency" not in sub.fallbacks else 0
            remaining = max(0, remaining - (spent if spent > 0 else share.minor))

    _join(outcome, subs, legs)
    if outcome.result is not None or any(o.note for o in legs):
        outcome.explanation = _explain_trip(
            llm,
            outcome,
            subs,
            legs,
            core._Budget(None if time_budget_seconds is None else now() + 60, now),
        )
        outcome.event("rendered", f"{len(outcome.explanation)} characters")
    return outcome


def _raise_cap(outcome: core.TripOutcome, legs: int, month_left_usd: float | None) -> None:
    """A multi-city trip's spending cap: per leg plus the trip's own calls, never past the month's
    budget (decision 13, A10). Only ever raised from the one-city cap, never lowered."""
    settings = get_settings()
    cap = settings.llm_leg_budget_usd * legs + settings.llm_trip_overhead_usd
    if month_left_usd is not None:
        cap = min(cap, month_left_usd)
    if outcome.ledger.cap_usd is not None and cap > outcome.ledger.cap_usd:
        outcome.ledger.cap_usd = cap


def _plan_one_city(
    outcome: core.TripOutcome,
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
) -> core.TripOutcome:
    budget = core._Budget(None if time_budget_seconds is None else now() + time_budget_seconds, now)
    core.plan_city(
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
        outcome.explanation = core._explain(llm, outcome, outcome.missing, outcome.budget_left)
        outcome.event("rendered", f"{len(outcome.explanation)} characters")
    LegOutcome.fill_single(outcome)
    return outcome


def _sub_outcome(
    trip: core.TripOutcome, leg: LegRequest, start: date, nights: int, c: TripConstraints
) -> core.TripOutcome:
    """One leg's working outcome: the trip's ledger, events prefixed with the city."""
    request = f"{nights} nights in {leg.city}"
    if leg.country:
        request += f" ({leg.country})"
    request += f" from {start:%Y-%m-%d}, for {c.travelers}"
    if c.interests:
        request += f"; interests: {', '.join(c.interests)}"
    sub = core.TripOutcome(
        request,
        ledger=trip.ledger,
        on_event=lambda stage, detail: trip.event(stage, f"{leg.city}: {detail}"),
    )
    sub.home_currency = trip.home_currency
    sub.constraints = c.for_leg(leg, start, nights, None)
    sub.prompt_versions = trip.prompt_versions
    return sub


def _fresh(stage: VerifyStage | None) -> VerifyStage | None:
    """The trip's verification stage with a leg's own round: its own cap of checked stops."""
    if stage is None:
        return None
    return dataclasses.replace(
        stage,
        lookups=0,
        not_looked_up=set(),
        checked=set(),
        unverified=set(),
        outcomes={},
        problems=[],
    )


def _point(
    repo: PlaceRepository,
    locate: Callable[[str, str | None], CatalogPoint | None] | None,
    sub: core.TripOutcome,
    leg_country: str | None,
) -> tuple[Point, str | None] | None:
    """Where a leg's city is (and its timezone, when loaded)."""
    if sub.city is not None:
        try:
            info = repo.city_info(sub.city)
        except psycopg.Error:
            info = None
        if info is not None and info.lat is not None and info.lon is not None:
            return Point(info.lat, info.lon, info.country), info.timezone
    c = sub.constraints
    if locate is not None and c is not None:
        found = locate(c.city, c.country or leg_country)
        if found is not None:
            return Point(found.lat, found.lon, found.country), None
    return None


def _transfer(
    outcome: core.TripOutcome,
    repo: PlaceRepository,
    locate: Callable[[str, str | None], CatalogPoint | None] | None,
    c: TripConstraints,
    a: core.TripOutcome,
    b: core.TripOutcome,
    leg_a: LegOutcome,
    leg_b: LegOutcome,
    rates: RateTable | None,
) -> PlannedTransfer | None:
    here, there = _point(repo, locate, a, c.country), _point(repo, locate, b, c.country)
    if here is None or there is None:
        outcome.event("transfers", f"{leg_a.name} → {leg_b.name}: couldn't estimate the journey")
        return None
    shift = _tz_shift(here[1], there[1], leg_b.start_date)
    est = estimate(here[0], there[0], tz_shift_minutes=shift)
    usd = Money.of(est.price_usd, "USD")
    price: Money | None = usd
    target = c.budget.currency if c.budget is not None else outcome.home_currency
    if target and target != "USD":
        price = rates.convert(usd, target) if rates and rates.can_convert("USD", target) else usd
    hours, minutes = divmod(est.minutes, 60)
    took = f"{hours} h {minutes:02d}" if hours else f"{minutes} min"
    outcome.event("transfers", f"{leg_a.name} → {leg_b.name}: {est.mode}, about {took}, estimated")
    return PlannedTransfer(
        leg_a.sequence, leg_b.sequence, leg_b.start_date, est, price, leg_a.name, leg_b.name
    )


def _tz_shift(a: str | None, b: str | None, on: date) -> int:
    """Minutes the destination's clock is ahead of the origin's on that date (0 if unknown)."""
    if not a or not b:
        return 0
    try:
        moment = datetime(on.year, on.month, on.day, 12, tzinfo=UTC)
        offset_a = moment.astimezone(ZoneInfo(a)).utcoffset() or timedelta(0)
        offset_b = moment.astimezone(ZoneInfo(b)).utcoffset() or timedelta(0)
    except (KeyError, ValueError):
        return 0
    return int((offset_b - offset_a).total_seconds() // 60)


def _arrival_window(est: TransferEstimate, c: TripConstraints) -> tuple[time, time]:
    """The arrival day: out once the traveler has reached the hotel, until the usual day end. An
    arrival too late for anything leaves an empty window."""
    if getattr(est, "arrives_next_day", False):
        return (c.day_end, c.day_end)
    start = (datetime.combine(date(2000, 1, 1), est.arrive) + ARRIVAL_BUFFER).time()
    if start <= est.arrive or start >= c.day_end:  # past midnight, or past the day's end
        return (c.day_end, c.day_end)
    return (max(start, c.day_start), c.day_end)


def _leg_basic(
    llm: ChatClient,
    sub: core.TripOutcome,
    leg: LegOutcome,
    today: date,
    already: str | None = None,
) -> None:
    """A basic itinerary for one leg's days, under the basic notice (fallback leg_basic)."""
    if "leg_basic" not in leg.fallbacks:
        leg.fallbacks.append("leg_basic")
    leg.mode = "basic"
    if already and already.startswith(core.BASIC_NOTICE):
        leg.note = already
        return
    sub.mode, sub.result = "full", None
    core._basic(llm, sub, sub.failure_reason or "the city couldn't be planned", today)
    leg.note = sub.explanation if _is_basic(sub) else None


def _is_basic(sub: core.TripOutcome) -> bool:
    return sub.mode == "basic"


def _join(outcome: core.TripOutcome, subs: list[core.TripOutcome], legs: list[LegOutcome]) -> None:
    """One plan from the legs: their days in order, merged names and checks, the worst mode."""
    outcome.legs = legs
    planned = [s for s in subs if s.result is not None]
    for s in subs:
        outcome.names.update(s.names)
        outcome.reasons.update(s.reasons)
        outcome.checks.update(s.checks)
        outcome.relaxed.extend(
            f"in {s.constraints.city if s.constraints else '?'}, {r}" for r in s.relaxed
        )
        for f in s.fallbacks:
            outcome.fall_back(f)
        if s.fx_rate_date is not None:
            outcome.fx_rate_date = s.fx_rate_date
        if s.walking_estimate is not None and outcome.walking_estimate is None:
            outcome.walking_estimate = s.walking_estimate
    if any("leg_basic" in leg.fallbacks for leg in legs):
        outcome.fall_back("leg_basic")
    outcome.city = next((leg.city for leg in legs if leg.city), None)
    if not planned:
        outcome.mode = "basic"
        outcome.status = "planned" if any(leg.note for leg in legs) else "failed"
        outcome.failure_reason = next((s.failure_reason for s in subs if s.failure_reason), None)
        outcome.result = None
        if outcome.status == "failed":
            outcome.event("degraded", "no city of the trip could be planned")
        return
    days: list[PlannedDay] = []
    dropped: list[DroppedStop] = []
    for s in planned:
        assert s.result is not None
        days.extend(s.result.days)
        dropped.extend(s.result.dropped)
    statuses = [s.result.status for s in planned if s.result is not None]
    status: SolveStatus = (
        "infeasible"
        if all(st in ("infeasible", "timeout") for st in statuses)
        else ("optimal" if all(st == "optimal" for st in statuses) else "feasible")
    )
    binding = "; ".join(
        f"{s.constraints.city}: {s.result.binding_constraint}"
        for s in planned
        if s.result is not None and s.result.binding_constraint and s.constraints is not None
    )
    outcome.result = SolveResult(
        status=status,
        days=tuple(sorted(days, key=lambda d: d.date)),
        dropped=tuple(dropped),
        binding_constraint=binding or None,
        hotel_id=planned[0].result.hotel_id if planned[0].result else None,
        cost_minor=sum(s.result.cost_minor for s in planned if s.result is not None),
        solver="greedy"
        if any(s.result and s.result.solver == "greedy" for s in planned)
        else "routing",
    )
    outcome.hotel_id = outcome.result.hotel_id
    modes = [leg.mode for leg in legs]
    outcome.mode = "degraded" if any(m != "full" for m in modes) else "full"
    reasons = [s.failure_reason for s in subs if s.failure_reason]
    outcome.failure_reason = reasons[0] if reasons and outcome.mode != "full" else None
    outcome.status = "planned" if status in ("optimal", "feasible") else "infeasible"


def _explain_trip(
    llm: ChatClient,
    outcome: core.TripOutcome,
    subs: list[core.TripOutcome],
    legs: list[LegOutcome],
    budget: Any,
) -> str:
    """One note for the whole trip; a plain template, city by city, if the call fails."""
    c = outcome.constraints
    assert c is not None
    facts_legs = []
    for sub, leg in zip(subs, legs, strict=True):
        entry: dict[str, Any] = {
            "city": leg.name,
            "dates": f"{leg.start_date}, {leg.nights} nights",
            "basic": leg.note is not None,
            "budget_share": None if leg.budget is None else str(leg.budget),
        }
        if sub.result is not None:
            scheduled = {st.place_id for d in sub.result.days for st in d.stops}
            entry.update(
                plan=summarize(sub.result, sub.names),
                why_these_places={
                    sub.names[pid]: list(sub.reasons.get(pid, ()))
                    for pid in scheduled
                    if pid in sub.names
                },
                infeasible=sub.result.status not in ("optimal", "feasible"),
                binding_constraint=sub.result.binding_constraint,
                relaxed_to_fit=sub.relaxed,
                named_places_not_found=sub.missing,
                walking_times="estimated" if sub.walking_estimate else "real",
                live_checks=core._live_checks(sub),
            )
        facts_legs.append(entry)
    facts = {
        "request": outcome.request,
        "legs": facts_legs,
        "transfers": [
            {
                "from": t.from_name,
                "to": t.to_name,
                "date": str(t.date),
                "mode": t.estimate.mode,
                "minutes": t.estimate.minutes,
                "price_per_traveler": None if t.price is None else str(t.price),
            }
            for t in outcome.transfers
        ],
        "budget_split": None
        if c.budget is None
        else "transfers first, then shared by nights, carrying what one city didn't use into"
        " the next",
        "prices_known": False,
    }
    if budget.room_for_a_call():
        try:
            result = llm.chat(
                model=get_settings().llm_model_primary,
                messages=[
                    {"role": "system", "content": prompts.load("explain_trip").render()},
                    {"role": "user", "content": json.dumps(facts, default=str)},
                ],
                purpose="explain",
                ledger=outcome.ledger,
                max_tokens=900,
            )
            if result.content:
                return result.content.strip()
        except (LLMUnavailable, BudgetExceeded) as exc:
            outcome.event("degraded", f"explanation failed: {exc}")
    outcome.fall_back("explanation")
    parts = []
    for sub, leg in zip(subs, legs, strict=True):
        if leg.note:
            parts.append(f"{leg.name} ({leg.nights} nights) couldn't be fully planned:\n{leg.note}")
        elif sub.result is not None:
            walking = "estimated from distance" if sub.walking_estimate else "real"
            parts.append(
                f"{leg.name}, {leg.nights} nights: every stop fits its opening hours, and walking"
                f" times are {walking}."
            )
    for t in outcome.transfers:
        parts.append(
            f"{t.from_name} to {t.to_name} on {t.date}: {t.estimate.mode}, about"
            f" {t.estimate.minutes // 60} h {t.estimate.minutes % 60:02d} (an estimate)."
        )
    return "\n\n".join(parts)
