"""The ladder's middle rungs (spec: degradation and fallback): an infeasible plan is re-solved
with its lowest-priority constraint relaxed, and a thin candidate pool is widened once.

Relaxation only touches what can free the binding constraint, lowest priority first, one step per
re-solve, and each step is reported so the explanation can say what was given up:

- a must-include place that can't be scheduled (closed on every trip day, or no room): it becomes
  optional, with the reason
- the budget can't cover a hotel plus the must-include places:
  1. lodging preferences: search hotels without them, for a cheaper one
  2. paid must-include places, the most expensive first

The budget itself, the dates and the day window are never relaxed: if nothing above frees the plan,
it stays infeasible and the explanation names the binding constraint. A relaxed plan is still a
full plan (mode "full"); it just says what it left out.
"""

from collections.abc import Callable

from backend.harness.tools import TripState, solve_itinerary
from backend.money import format_minor
from backend.retrieval.queries import PlaceQuery
from backend.solvers.itinerary import explain_drop

MAX_STEPS = 4
MIN_STOPS_PER_DAY = 1  # fewer places to visit than this per trip day is a thin pool
HOTEL_SEARCH_LIMIT = 15


def relax_until_feasible(state: TripState, on_step: Callable[[str], object]) -> list[str]:
    """Re-solve with one constraint relaxed at a time until the plan is feasible or nothing
    relaxable is left. Returns what was relaxed, in order, each phrased to follow "To make it
    fit, we"."""
    relaxed: list[str] = []
    widened_hotels = False
    while _infeasible(state) and len(relaxed) < MAX_STEPS:
        step = _must_include_step(state)
        if step is None and _binding(state) == "budget":
            if not widened_hotels:
                widened_hotels = True
                step = _hotel_step(state)
            if step is None:
                step = _paid_must_include_step(state)
        if step is None:
            break
        relaxed.append(step)
        on_step(step)
        solve_itinerary(state, {})
    return relaxed


def stop_count(state: TripState) -> int:
    return sum(1 for pid in state.stops if pid not in state.avoid)


def thin_pool(state: TripState) -> bool:
    """Fewer places to visit than trip days, which leaves a day empty, or nothing to solve with
    at all (no hotel found, so no plan)."""
    return (
        state.result is None
        or not state.hotels
        or stop_count(state) < MIN_STOPS_PER_DAY * state.constraints.nights
    )


def widen_pool(state: TripState) -> None:
    """One broad search, without the interests or aspect filters that narrowed the pool."""
    nights = state.constraints.nights
    state.add(
        state.repo.search(
            PlaceQuery(
                city=state.city,
                text="top sights",
                categories=("attraction", "venue"),
                limit=3 * nights,
            )
        )
    )
    state.add(
        state.repo.search(
            PlaceQuery(
                city=state.city, text="local food", categories=("restaurant",), limit=2 * nights
            )
        )
    )
    if not state.hotels:
        state.add(
            state.repo.search(
                PlaceQuery(city=state.city, text="hotel", categories=("hotel",), limit=6)
            )
        )


def _infeasible(state: TripState) -> bool:
    return state.result is not None and state.result.status == "infeasible"


def _binding(state: TripState) -> str | None:
    """The kind of binding constraint: the solvers' contract prefixes it ("budget: ...")."""
    binding = state.result.binding_constraint if state.result else None
    return binding.partition(":")[0] if binding else None


def _must_include_step(state: TripState) -> str | None:
    assert state.result is not None
    visited = {s.place_id for d in state.result.days for s in d.stops}
    if not state.result.days:
        return None  # nothing was routed (a budget shortfall), so nothing was left out yet
    reasons = {d.place_id: d.reason for d in state.result.dropped}
    missing = [pid for pid in state.must_include if pid not in visited]
    if not missing:
        return None
    parts = []
    for pid in missing:
        asked = state.must_include.pop(pid)
        parts.append(f"{asked} ({explain_drop(reasons.get(pid, 'no_room'))})")
    return f"planned without {', '.join(parts)}"


def _hotel_step(state: TripState) -> str | None:
    hits = state.repo.search(
        PlaceQuery(city=state.city, text="hotel", categories=("hotel",), limit=HOTEL_SEARCH_LIMIT)
    )
    new = [h for h in hits if h.id not in state.hotels]
    if not new:
        return None
    state.add(new)
    prefs = state.constraints.lodging_prefs
    if prefs:
        return f"looked beyond your lodging preferences ({', '.join(prefs)}) for a hotel in budget"
    return "looked at more hotels for one in budget"


def _paid_must_include_step(state: TripState) -> str | None:
    paid = [
        (state.stops[pid].price_minor or 0, pid)
        for pid in state.must_include
        if pid in state.stops and (state.stops[pid].price_minor or 0) > 0
    ]
    if not paid:
        return None
    price, pid = max(paid)
    asked = state.must_include.pop(pid)
    return (
        f"left out {asked}, whose {format_minor(price, state.currency)} entry didn't fit the budget"
    )
