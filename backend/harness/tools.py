"""The agent's tools and the state they share for one trip (spec: tool loop).

Each tool has a name, a strict JSON schema and a handler. Handlers return small JSON-able dicts:
everything the model reads costs tokens, so results carry ids, names and the few facts the model
needs to decide its next step, not whole records. A handler error goes back to the model as a
tool result, so it can correct itself; it never ends the trip.

Registered now: search_places, get_place_details, solve_itinerary. Verification isn't a tool the
agent chooses to call: it runs before every solve (TripState.before_solve), so no plan is ever
solved on unchecked hours. build_links (Phase 9) joins the registry when that layer exists.
"""

import dataclasses
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import Any

from backend.harness.constraints import TripConstraints, going_out_days
from backend.money import Money
from backend.pipeline.parse_hours import effective_spans
from backend.rates import RateTable
from backend.retrieval.candidates import SolverInput, TripRequestParts, build
from backend.retrieval.queries import Area, PlaceHit, PlaceQuery, merge
from backend.retrieval.repository import PlaceRepository
from backend.solvers import chain
from backend.solvers.models import BAR_VISIT_MINUTES, SolveResult, clock

CATEGORIES = ["attraction", "restaurant", "venue", "hotel"]
QUIET_FLOOR = 0.2  # "quiet" means a noise score at least this good (scores run -1..1)
WALKABLE_FLOOR = 0.2
MAX_RESULTS = 15
MIN_NEARBY = 3  # fewer results than this (or than asked for) around a place widens the radius
WIDEN_FACTOR = 2


@dataclass
class TripState:
    """What one trip's tools have found so far. The harness reads it after the loop."""

    city: str  # slug
    constraints: TripConstraints
    repo: PlaceRepository
    ensure_travel_times: Callable[[Sequence[str]], object]
    chain_options: chain.ChainOptions = field(default_factory=chain.ChainOptions)
    stops: dict[str, PlaceHit] = field(default_factory=dict)
    hotels: dict[str, PlaceHit] = field(default_factory=dict)
    must_include: dict[str, str] = field(default_factory=dict)  # place id -> name asked for
    avoid: set[str] = field(default_factory=set)  # place ids the traveler wants skipped
    solver_input: SolverInput | None = None
    result: SolveResult | None = None
    solves: int = 0
    currency: str | None = None  # the city's (ISO 4217): what its places' prices are in
    rates: RateTable | None = None  # exchange rates, when available (decision 9)
    # Runs before every solve: the verification stage (backend/harness/verify.py), when wired.
    before_solve: Callable[["TripState"], object] | None = None
    # Dates with their own window (decision 13): a multi-city leg's arrival day.
    day_windows: dict[date, tuple[time, time]] = field(default_factory=dict)

    def add(self, hits: Sequence[PlaceHit]) -> None:
        for hit in hits:
            pool = self.hotels if hit.category == "hotel" else self.stops
            pool[hit.id] = merge([pool[hit.id]], [hit])[0] if hit.id in pool else hit

    def applicable_budget(self) -> Money | None:
        """The budget, if the prices can be compared with it: they're in its currency, or there
        are rates to convert them. Otherwise it is left out of the solve, and the harness says
        so."""
        budget = self.constraints.budget
        if budget is None or self.currency is None:
            return None
        if budget.currency == self.currency:
            return budget
        if self.rates is not None and self.rates.can_convert(self.currency, budget.currency):
            return budget
        return None

    def names(self) -> dict[str, str]:
        return {h.id: h.name for h in [*self.stops.values(), *self.hotels.values()]}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[TripState, dict[str, Any]], dict[str, Any]]

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
                "strict": True,
            },
        }


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


# --- search_places -------------------------------------------------------------------------------


def search_places(state: TripState, args: dict[str, Any]) -> dict[str, Any]:
    categories = [c for c in args["categories"] if c in CATEGORIES]
    aspects: list[tuple[str, float]] = []
    if args["quiet"]:
        aspects.append(("noise", QUIET_FLOOR))
    if args["walkable"]:
        aspects.append(("walkability", WALKABLE_FLOOR))
    area = None
    if args["near_place_id"]:
        anchor = state.stops.get(args["near_place_id"]) or state.hotels.get(args["near_place_id"])
        if anchor is None:
            return {"error": "near_place_id must be an id from an earlier result"}
        area = Area(anchor.lat, anchor.lon, float(args["radius_m"] or 1500))
    query = PlaceQuery(
        city=state.city,
        text=args["query"],
        categories=tuple(categories),
        area=area,
        min_aspects=tuple(aspects),
        limit=max(1, min(int(args["limit"] or 10), MAX_RESULTS)),
    )
    hits = state.repo.search(query)
    # Too little nearby: widen the radius once (spec: degradation), and say so.
    widened = area is not None and len(hits) < min(query.limit, MIN_NEARBY)
    if widened and area is not None:
        area = Area(area.lat, area.lon, area.radius_m * WIDEN_FACTOR)
        hits = state.repo.search(dataclasses.replace(query, area=area))
    state.add(hits)
    return {
        **({"radius_m": round(area.radius_m), "widened": True} if widened and area else {}),
        "results": [
            {
                "id": h.id,
                "name": h.name,
                "category": h.category,
                "match": None if h.similarity is None else round(h.similarity, 2),
                **({"distance_m": round(h.distance_m)} if h.distance_m is not None else {}),
            }
            for h in hits
        ],
        "pool": {"stops": len(state.stops), "hotels": len(state.hotels)},
    }


SEARCH = Tool(
    "search_places",
    "Find places in the trip's city by meaning, optionally near a place already found. Only places "
    "with known opening hours are returned (hotels always). Every result joins the candidate pool "
    "the solver will choose from.",
    _object(
        {
            "query": {"type": "string", "description": "what the places should be about"},
            "categories": {
                "type": "array",
                "items": {"type": "string", "enum": CATEGORIES},
                "description": "empty for any",
            },
            "near_place_id": {
                "type": ["string", "null"],
                "description": "an id from an earlier result to search around",
            },
            "radius_m": {
                "type": ["integer", "null"],
                "description": "with near_place_id; 1500. Doubled once if too little is found",
            },
            "quiet": {"type": "boolean", "description": "only places scored as quiet"},
            "walkable": {"type": "boolean", "description": "only places in walkable areas"},
            "limit": {"type": ["integer", "null"], "description": f"1-{MAX_RESULTS}, default 10"},
        }
    ),
    search_places,
)


# --- get_place_details ---------------------------------------------------------------------------


def get_place_details(state: TripState, args: dict[str, Any]) -> dict[str, Any]:
    ids = [i for i in args["place_ids"][:10] if i in state.stops or i in state.hotels]
    hours = state.repo.hours(ids)
    trip_days = [
        state.constraints.start_date + timedelta(days=i) for i in range(state.constraints.nights)
    ]
    details = []
    for pid in ids:
        hit = state.stops.get(pid) or state.hotels[pid]
        place_hours = hours.get(pid)
        opening = {}
        for day in trip_days:
            spans = (
                effective_spans(place_hours.weekly, place_hours.exceptions, day)
                if place_hours
                else []
            )
            opening[str(day)] = (
                (", ".join(f"{s.opens:%H:%M}-{s.closes:%H:%M}" for s in spans) or "closed")
                if place_hours
                else "unknown"
            )
        details.append(
            {
                "id": pid,
                "name": hit.name,
                "category": hit.category,
                "description": (hit.description or "")[:200],
                "hours_on_trip_days": opening,
                "aspects": {k: round(v, 2) for k, v in hit.aspects.items()},
                "price": None
                if hit.price_minor is None or state.currency is None
                else str(Money(hit.price_minor, state.currency)),
            }
        )
    return {"places": details}


DETAILS = Tool(
    "get_place_details",
    "Opening hours on each trip day, description, aspect scores (noise: positive is quiet; "
    "walkability) and price for up to 10 places from earlier results.",
    _object({"place_ids": {"type": "array", "items": {"type": "string"}}}),
    get_place_details,
)


# --- solve_itinerary -----------------------------------------------------------------------------


def solve_itinerary(state: TripState, args: dict[str, Any]) -> dict[str, Any]:
    if not state.hotels:
        return {"error": "no hotels in the pool yet: search for lodging first"}
    if not state.stops:
        return {"error": "no places to visit in the pool yet: search first"}
    if state.before_solve is not None:
        state.before_solve(state)
    c = state.constraints
    stops = [h for h in state.stops.values() if h.id not in state.avoid]
    dates = tuple(c.start_date + timedelta(days=i) for i in range(c.nights))
    nightlife, windows = nights_out(c, dates, dict(state.day_windows))
    request = TripRequestParts(
        dates=dates,
        day_start=c.day_start,
        day_end=c.day_end,
        travelers=c.travelers,
        budget_minor=budget.minor if (budget := state.applicable_budget()) else None,
        # With a budget, the solvers work in its currency (prices converted); else in the city's.
        currency=budget.currency if budget else state.currency,
        prices_in=state.currency,
        rates=state.rates,
        must_include=frozenset(state.must_include),
        day_windows=tuple((d, a, b) for d, (a, b) in sorted(windows.items())),
        max_stops=c.max_stops,
        free_blocks=tuple((b.start, b.end) for b in c.free_blocks),
        nightlife=nightlife,
        rides=c.rides,
    )
    solver_input = build(
        state.repo, request, stops, list(state.hotels.values()), state.ensure_travel_times
    )
    result = chain.plan_trip(
        solver_input.trip,
        solver_input.hotels,
        solver_input.candidates,
        solver_input.matrix,
        state.chain_options,
    )
    state.solver_input, state.result = solver_input, result
    state.solves += 1
    return summarize(result, state.names())


EVENING_OUT = time(19, 30)  # when a night out starts, after dinner
DEFAULT_OUT_UNTIL = time(23, 0)
MINUTES_PER_BAR = BAR_VISIT_MINUTES + 15  # each bar, and getting to the next


def nights_out(
    c: TripConstraints, dates: tuple[date, ...], windows: dict[date, tuple[time, time]]
) -> tuple[tuple[tuple[date, int], ...], dict[date, tuple[time, time]]]:
    """Bars each night (none on nights in), and the day windows with going-out nights running
    until the traveler said. Nothing said about nights out: () (bars on any evening, a couple a
    night) and the windows unchanged."""
    if c.nightlife_nights is None:
        return (), windows
    until = c.nightlife_until or DEFAULT_OUT_UNTIL
    span = (until.hour * 60 + until.minute) - (EVENING_OUT.hour * 60 + EVENING_OUT.minute)
    bars = max(1, round(span / MINUTES_PER_BAR))
    out = {dates[i] for i in going_out_days(len(dates), c.nightlife_nights)}
    windows = dict(windows)
    for day in out:
        start, end = windows.get(day, (c.day_start, c.day_end))
        windows[day] = (start, max(end, until))
    return tuple((d, bars if d in out else 0) for d in dates), windows


SOLVE = Tool(
    "solve_itinerary",
    "Plan the trip from the whole candidate pool: picks the hotel, fits stops to opening hours, "
    "walking times, meal slots and the budget. Returns the plan, or why it is infeasible.",
    _object({}),
    solve_itinerary,
)


def summarize(result: SolveResult, names: dict[str, str]) -> dict[str, Any]:
    dropped: dict[str, int] = {}
    for d in result.dropped:
        dropped[d.reason] = dropped.get(d.reason, 0) + 1
    return {
        "status": result.status,
        "binding_constraint": result.binding_constraint,
        "hotel": names.get(result.hotel_id or ""),
        "days": [
            {
                "date": str(day.date),
                "stops": [
                    f"{clock(s.arrival):%H:%M} {names.get(s.place_id, s.place_id)}"
                    + (f" ({s.meal})" if s.meal else "")
                    for s in day.stops
                ],
                "walking_minutes": day.travel_minutes,
            }
            for day in result.days
        ],
        "dropped": dropped,
    }


TOOLS = {t.name: t for t in (SEARCH, DETAILS, SOLVE)}


def run_tool(state: TripState, name: str, arguments: str) -> dict[str, Any]:
    tool = TOOLS.get(name)
    if tool is None:
        return {"error": f"no tool named {name!r}"}
    try:
        args = json.loads(arguments or "{}")
        return tool.handler(state, args)
    except (ValueError, KeyError, TypeError, LookupError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
