"""The full solver chain behind the agent's `solve_itinerary` tool. One call, one SolveResult.

1. Budget: per hotel, the most valuable affordable stops (budget.py). No hotel works -> infeasible,
   naming the shortfall.
2. Stay area: choose among the affordable hotels (stay_area.py).
3. Route: the chosen hotel's affordable stops (itinerary.py). If routing errors or finds nothing
   in time, the greedy scheduler stands in, and the result says solver="greedy" so the harness can
   mark the trip degraded.

The order guarantees the budget: routing only ever drops stops from an already-affordable set.
"""

import dataclasses
import logging
from dataclasses import dataclass, field

from backend.solvers import budget, greedy, itinerary, stay_area
from backend.solvers.models import (
    Candidate,
    DroppedStop,
    Hotel,
    SolveResult,
    TravelMatrix,
    TripSpec,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChainOptions:
    routing: itinerary.SolveOptions = field(default_factory=itinerary.SolveOptions)
    tier2: bool = True
    tier2_max_hotels: int = 10
    tier2_budget_seconds: float = 30


def plan_trip(
    trip: TripSpec,
    hotels: list[Hotel],
    candidates: list[Candidate],
    matrix: TravelMatrix,
    options: ChainOptions | None = None,
) -> SolveResult:
    options = options or ChainOptions()
    packed = budget.options(trip, hotels, candidates)
    if isinstance(packed, budget.Shortfall):
        return SolveResult(
            status="infeasible",
            days=(),
            dropped=tuple(DroppedStop(c.place_id, "over_budget") for c in candidates),
            binding_constraint=packed.binding_constraint,
        )

    by_hotel = {o.hotel.place_id: o for o in packed}
    choice = stay_area.choose(
        trip,
        [o.hotel for o in packed],
        lambda h: list(by_hotel[h.place_id].affordable),
        matrix,
        all_candidates=candidates,
        tier2=options.tier2,
        max_hotels=options.tier2_max_hotels,
        budget_seconds=options.tier2_budget_seconds,
    )
    option = by_hotel[choice.hotel.place_id]
    result = _route(trip, option.hotel, list(option.affordable), matrix, options.routing)
    over = tuple(DroppedStop(c.place_id, "over_budget") for c in option.over_budget)
    return dataclasses.replace(result, dropped=result.dropped + over)


def _route(
    trip: TripSpec,
    hotel: Hotel,
    candidates: list[Candidate],
    matrix: TravelMatrix,
    options: itinerary.SolveOptions,
) -> SolveResult:
    try:
        result = itinerary.solve(trip, hotel, candidates, matrix, options)
    except Exception:
        logger.exception("routing solver failed; using the greedy scheduler")
        return greedy.solve(trip, hotel, candidates, matrix)
    if result.status == "timeout":
        logger.warning("routing solver found nothing in time; using the greedy scheduler")
        return greedy.solve(trip, hotel, candidates, matrix)
    return result
