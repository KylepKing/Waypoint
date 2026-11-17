"""Budget packager: exactly one hotel, plus the most valuable set of paid stops the budget allows.

A knapsack per hotel (OR-Tools, exact to the cent): each stop's weight is its price times
travelers, its value its interest match plus one, so an affordable stop of zero interest still
beats leaving money unspent. The hotel's nights and every must-include stop are paid for first.

The packager runs before routing, so everything the router later chooses is already affordable:
dropping stops during routing only ever lowers the cost.
"""

from dataclasses import dataclass

from ortools.algorithms.python import knapsack_solver

from backend.money import format_minor
from backend.solvers.models import Candidate, Hotel, TripSpec


@dataclass(frozen=True)
class BudgetOption:
    hotel: Hotel
    affordable: tuple[Candidate, ...]  # the stops to hand the router
    over_budget: tuple[Candidate, ...]  # paid stops the budget can't also cover
    cost_minor: int  # hotel plus every affordable stop: the most the trip can cost


@dataclass(frozen=True)
class Shortfall:
    """No hotel works. `binding_constraint` is ready for the explanation stage."""

    short_by_minor: int
    hotel: Hotel
    currency: str | None = None

    @property
    def binding_constraint(self) -> str:
        return (
            f"budget: {format_minor(self.short_by_minor, self.currency)} short for the nights"
            " at the cheapest"
            f" hotel ({self.hotel.name}) plus the must-include places"
        )


def pack(trip: TripSpec, hotel: Hotel, candidates: list[Candidate]) -> BudgetOption | int:
    """The best affordable set with this hotel, or how far short (in minor units) the essentials
    are."""
    hotel_cost = trip.nights * hotel.price_minor_per_night
    if trip.budget_minor is None:
        return BudgetOption(hotel, tuple(candidates), (), hotel_cost + _cost(trip, candidates))

    forced = [c for c in candidates if c.must_include or c.price_minor == 0]
    optional = [c for c in candidates if not (c.must_include or c.price_minor == 0)]
    remaining = trip.budget_minor - hotel_cost - _cost(trip, forced)
    if remaining < 0:
        return -remaining

    chosen = _knapsack(trip, optional, remaining)
    affordable = forced + [c for i, c in enumerate(optional) if i in chosen]
    over = tuple(c for i, c in enumerate(optional) if i not in chosen)
    # Keep the caller's order, so routing ties break the same way with or without a budget.
    keep = {c.place_id for c in affordable}
    return BudgetOption(
        hotel,
        tuple(c for c in candidates if c.place_id in keep),
        over,
        hotel_cost + _cost(trip, affordable),
    )


def options(
    trip: TripSpec, hotels: list[Hotel], candidates: list[Candidate]
) -> list[BudgetOption] | Shortfall:
    """One option per hotel the budget allows, or the smallest shortfall if none does."""
    found, shortfalls = [], []
    for hotel in hotels:
        result = pack(trip, hotel, candidates)
        if isinstance(result, BudgetOption):
            found.append(result)
        else:
            shortfalls.append((result, hotel.place_id, hotel))
    if found:
        return found
    if not shortfalls:
        raise ValueError("no hotels to choose from")
    short, _, hotel = min(shortfalls)
    return Shortfall(short, hotel, trip.currency)


def _cost(trip: TripSpec, stops: list[Candidate]) -> int:
    return trip.travelers * sum(c.price_minor for c in stops)


def _knapsack(trip: TripSpec, items: list[Candidate], capacity: int) -> set[int]:
    if not items:
        return set()
    solver = knapsack_solver.KnapsackSolver(
        knapsack_solver.SolverType.KNAPSACK_MULTIDIMENSION_BRANCH_AND_BOUND_SOLVER, "budget"
    )
    solver.init(
        [max(c.value, 0) + 1 for c in items],
        [[c.price_minor * trip.travelers for c in items]],
        [capacity],
    )
    solver.solve()
    return {i for i in range(len(items)) if solver.best_solution_contains(i)}
