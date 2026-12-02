"""Multi-day itinerary routing: OR-Tools vehicle routing with time windows, hotel as depot.

Each trip day is one vehicle that leaves the hotel at day_start and must be back by day_end. A
candidate gets one node per day it can be visited, carrying that date's opening hours, and all of
a candidate's nodes share a disjunction: it is visited at most once in the trip, or dropped at a
penalty that grows with its interest value. So the solver drops low-value stops when the days are
full instead of failing, and decides which day each stop belongs on. (The spec sketches one solve
per day; solving the days together lets a stop move to the day it fits best, which a day-by-day
solve can't do.)

A must-include place carries a penalty so large the solver only drops it when it truly can't fit.
If it is dropped anyway, the result is "infeasible" and names that place as the binding constraint.

Meals: a place to eat gets one node per day *and meal slot*, timed to fit inside that slot, and each
slot is a capacity-1 dimension per day, so a day holds at most one lunch and one dinner. Places to
eat also carry MEAL_PENALTY on top of their usual drop penalty, so the solver fills lunch and dinner
whenever a restaurant can fit, even when the sights around them score higher. (A soft lower bound
on each slot would say this more directly, but OR-Tools' search returned empty days with one.)
"""

from dataclasses import dataclass
from typing import Literal

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from backend.solvers.models import (
    Candidate,
    DroppedStop,
    DropReason,
    Hotel,
    MealSlot,
    PlannedDay,
    SolveResult,
    SolveStatus,
    TravelMatrix,
    TripSpec,
)
from backend.solvers.schedule import (
    Interval,
    forward_pass,
    open_during_day,
    slots_for,
    start_intervals,
)

# Dropping a stop costs this many minutes of walking, plus more for higher interest value. A
# value-100 stop is worth a 330-minute detour; time windows bound what is possible long before.
PENALTY_BASE = 30
PENALTY_PER_VALUE = 3
MUST_INCLUDE_PENALTY = 10_000_000
MEAL_PENALTY = 600  # extra drop penalty for a place to eat: a skipped meal is worth 10h of walking
UNROUTABLE = 100_000  # transit for a missing pair: longer than any day, so never taken
HORIZON = 2 * 24 * 60

_STATUS = routing_enums_pb2.RoutingSearchStatus
_METAHEURISTIC = {
    "guided": routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH,
    "greedy": routing_enums_pb2.LocalSearchMetaheuristic.GREEDY_DESCENT,
}


@dataclass(frozen=True)
class SolveOptions:
    """`guided` keeps improving until the time limit, so it always uses all of it; `greedy` stops
    at the first local optimum, typically well under a second. Stay-area tier 2 uses `greedy`."""

    time_limit_seconds: float = 10
    search: Literal["guided", "greedy"] = "guided"


@dataclass(frozen=True)
class _Node:
    candidate: int  # index into candidates
    day: int  # index into trip.dates
    intervals: tuple[Interval, ...]
    slot: MealSlot | None


def solve(
    trip: TripSpec,
    hotel: Hotel,
    candidates: list[Candidate],
    matrix: TravelMatrix,
    options: SolveOptions | None = None,
) -> SolveResult:
    options = options or SolveOptions()
    nodes, unplaceable = _build_nodes(trip, hotel, candidates, matrix)
    if not nodes:
        return _result("feasible", trip, hotel, candidates, [], unplaceable)

    manager = pywrapcp.RoutingIndexManager(len(nodes) + 1, len(trip.dates), 0)
    routing = pywrapcp.RoutingModel(manager)
    place_ids = [hotel.place_id] + [candidates[n.candidate].place_id for n in nodes]
    service = [0] + [candidates[n.candidate].visit_minutes for n in nodes]
    walk = [
        [UNROUTABLE if (m := matrix.minutes(a, b)) is None else m for b in place_ids]
        for a in place_ids
    ]

    def travel(i: int, j: int) -> int:
        return int(walk[manager.IndexToNode(i)][manager.IndexToNode(j)])

    def transit(i: int, j: int) -> int:
        return int(service[manager.IndexToNode(i)]) + travel(i, j)

    routing.SetArcCostEvaluatorOfAllVehicles(routing.RegisterTransitCallback(travel))
    routing.AddDimension(routing.RegisterTransitCallback(transit), HORIZON, HORIZON, False, "time")
    time_dim = routing.GetDimensionOrDie("time")

    for vehicle, day in enumerate(trip.dates):
        start, end = trip.window(day)
        for index in (routing.Start(vehicle), routing.End(vehicle)):
            time_dim.CumulVar(index).SetRange(start, end)

    copies: dict[int, list[int]] = {}
    for node_number, node in enumerate(nodes, start=1):
        index = manager.NodeToIndex(node_number)
        cumul = time_dim.CumulVar(index)
        cumul.SetRange(node.intervals[0][0], node.intervals[-1][1])
        for (_, gap_start), (gap_end, _) in zip(node.intervals, node.intervals[1:], strict=False):
            cumul.RemoveInterval(gap_start + 1, gap_end - 1)
        routing.VehicleVar(index).SetValues([-1, node.day])
        copies.setdefault(node.candidate, []).append(index)

    for c, indices in copies.items():
        routing.AddDisjunction(indices, drop_penalty(candidates[c], trip), 1)

    for slot in trip.meals:
        # Leaving a node that fills this slot uses up the day's one unit of it.
        fills = [0] + [1 if n.slot == slot else 0 for n in nodes]
        callback = routing.RegisterUnaryTransitCallback(
            lambda i, fills=fills: fills[manager.IndexToNode(i)]
        )
        routing.AddDimension(callback, 0, 1, True, f"meal:{slot.name}")

    # Pace: at most max_stops visits a day, meals included.
    if trip.max_stops is not None:
        ones = [0] + [1] * len(nodes)
        each = routing.RegisterUnaryTransitCallback(lambda i: ones[manager.IndexToNode(i)])
        routing.AddDimensionWithVehicleCapacity(
            each, 0, [trip.max_stops] * len(trip.dates), True, "stops"
        )
    # Nightlife: at most bars_on(day) bars a night.
    is_bar = [0] + [1 if candidates[n.candidate].bar else 0 for n in nodes]
    if any(is_bar):
        bars = routing.RegisterUnaryTransitCallback(lambda i: is_bar[manager.IndexToNode(i)])
        routing.AddDimensionWithVehicleCapacity(
            bars, 0, [trip.bars_on(day) for day in trip.dates], True, "bars"
        )

    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = (
        routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    )
    params.local_search_metaheuristic = _METAHEURISTIC[options.search]
    params.time_limit.FromMilliseconds(int(options.time_limit_seconds * 1000))

    solution = routing.SolveWithParameters(params)
    status = _status(routing.status(), solution is not None)
    if solution is None:
        return _result(status, trip, hotel, candidates, [], unplaceable, "no feasible route")

    days = []
    for vehicle, day in enumerate(trip.dates):
        order, slots = [], []
        index = routing.Start(vehicle)
        while not routing.IsEnd(index := solution.Value(routing.NextVar(index))):
            node = nodes[manager.IndexToNode(index) - 1]
            order.append(candidates[node.candidate])
            slots.append(node.slot)
        planned = forward_pass(order, day, hotel, trip, matrix, slots)
        if planned is None:  # cannot happen for a route the solver accepted; fail loudly if it does
            raise AssertionError(f"solver route for {day} fails the forward pass")
        days.append(planned)
    return _result(status, trip, hotel, candidates, days, unplaceable)


def drop_penalty(candidate: Candidate, trip: TripSpec) -> int:
    """What leaving this stop out costs, in minutes of walking the solver would trade for it."""
    if candidate.must_include:
        return MUST_INCLUDE_PENALTY
    meal = MEAL_PENALTY if candidate.meal and trip.meals else 0
    return PENALTY_BASE + PENALTY_PER_VALUE * max(candidate.value, 0) + meal


def _build_nodes(
    trip: TripSpec, hotel: Hotel, candidates: list[Candidate], matrix: TravelMatrix
) -> tuple[list[_Node], dict[int, DropReason]]:
    nodes: list[_Node] = []
    unplaceable: dict[int, DropReason] = {}
    for c, candidate in enumerate(candidates):
        to_hotel = matrix.minutes(candidate.place_id, hotel.place_id)
        from_hotel = matrix.minutes(hotel.place_id, candidate.place_id)
        if to_hotel is None or from_hotel is None:
            unplaceable[c] = "unreachable"
            continue
        mine = [
            _Node(c, d, tuple(iv), slot)
            for d, day in enumerate(trip.dates)
            for slot in slots_for(candidate, trip)
            if (iv := start_intervals(candidate, day, trip, slot))
        ]
        if mine:
            nodes.extend(mine)
        else:
            opens_at_all = any(open_during_day(candidate, day, trip) for day in trip.dates)
            unplaceable[c] = "no_room" if opens_at_all else "closed"
    return nodes, unplaceable


def _status(code: int, found: bool) -> SolveStatus:
    if code == _STATUS.ROUTING_OPTIMAL:
        return "optimal"
    if code == _STATUS.ROUTING_FAIL_TIMEOUT or (code == _STATUS.ROUTING_NOT_SOLVED and not found):
        return "timeout"
    return "feasible" if found else "infeasible"


def _result(
    status: SolveStatus,
    trip: TripSpec,
    hotel: Hotel,
    candidates: list[Candidate],
    days: list[PlannedDay],
    unplaceable: dict[int, DropReason],
    binding: str | None = None,
) -> SolveResult:
    return assemble(status, trip, hotel, candidates, days, unplaceable, binding, "routing")


def assemble(
    status: SolveStatus,
    trip: TripSpec,
    hotel: Hotel,
    candidates: list[Candidate],
    days: list[PlannedDay],
    unplaceable: dict[int, DropReason],
    binding: str | None,
    solver: Literal["routing", "greedy"],
) -> SolveResult:
    """Common tail of both schedulers: what was dropped and why, cost, and must-include checks."""
    visited = {stop.place_id for day in days for stop in day.stops}
    dropped = tuple(
        DroppedStop(c.place_id, unplaceable.get(i, "no_room"))
        for i, c in enumerate(candidates)
        if c.place_id not in visited
    )
    missing = [c for c in candidates if c.must_include and c.place_id not in visited]
    if missing and status in ("optimal", "feasible"):
        status = "infeasible"
        reason = {d.place_id: d.reason for d in dropped}[missing[0].place_id]
        binding = f"must_include: {missing[0].name} ({explain_drop(reason)})"
    cost = trip.nights * hotel.price_minor_per_night + trip.travelers * sum(
        c.price_minor for c in candidates if c.place_id in visited
    )
    return SolveResult(
        status=status,
        days=tuple(days),
        dropped=dropped,
        binding_constraint=binding,
        hotel_id=hotel.place_id,
        cost_minor=cost,
        solver=solver,
    )


def explain_drop(reason: DropReason) -> str:
    return {
        "closed": "closed on every day of the trip",
        "unreachable": "no walking route from the hotel",
        "no_room": "doesn't fit any day's hours, meal times and travel",
        "over_budget": "over budget",
    }[reason]
