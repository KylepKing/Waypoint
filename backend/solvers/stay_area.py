"""Stay-area optimizer: which hotel to base the trip at. Two tiers, per the spec.

Tier 1 (centroid) clusters the candidate stops, weights each cluster by the value of the stops in
it, and ranks hotels by weighted distance to the cluster centres. Instant, but blind to opening
hours and real walking routes.

Tier 2 (full evaluation) takes tier 1's best few hotels and runs the actual multi-day itinerary
solve from each, then picks the lowest-scoring plan by the router's own objective (walking minutes
plus the penalties for stops left out), so a hotel can't win by being too far away to visit
anything. If tier 2 runs out of its time budget, tier 1's pick stands.

The solves run one after another. The spec suggests running them in parallel, but OR-Tools holds
Python's GIL while it searches: four solves took the same time on four threads as on one. Each
uses the router's quick `greedy` search, so ten hotels take a few seconds.

Walking times for tier 1 are straight-line estimates: real times exist only for pairs already in
travel_times, and tier 1 exists to avoid needing all of them.
"""

import math
import time as clock
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np
from sklearn.cluster import KMeans

from backend.solvers import itinerary
from backend.solvers.models import Candidate, Hotel, Location, SolveResult, TravelMatrix, TripSpec


@dataclass(frozen=True)
class RankedHotel:
    hotel: Hotel
    score: float  # value-weighted mean distance to cluster centres, metres; lower is better


@dataclass(frozen=True)
class StayChoice:
    hotel: Hotel
    tier: int  # which tier made the final call
    result: SolveResult | None  # the winning tier-2 plan; None when tier 1 decided
    ranking: tuple[RankedHotel, ...]
    evaluated: tuple[tuple[str, SolveResult], ...] = ()  # every tier-2 plan, by hotel id


def rank_by_centroid(
    trip: TripSpec, hotels: Sequence[Hotel], candidates: Sequence[Candidate]
) -> list[RankedHotel]:
    """Tier 1. Clusters stops into about one area per day of the trip."""
    if not candidates:
        return [RankedHotel(h, 0.0) for h in hotels]
    points = np.array([[c.location.lat, c.location.lon] for c in candidates])
    weights = np.array([max(c.value, 0) + 1 for c in candidates], dtype=float)
    k = max(1, min(trip.nights, len(np.unique(points, axis=0))))
    labels = KMeans(n_clusters=k, n_init=10, random_state=0).fit_predict(
        points, sample_weight=weights
    )
    centres = []
    for cluster in range(k):
        members = labels == cluster
        lat, lon = np.average(points[members], axis=0, weights=weights[members])
        centres.append((Location(float(lat), float(lon)), float(weights[members].sum())))
    total = sum(w for _, w in centres)
    ranked = [
        RankedHotel(h, sum(w * metres(h.location, c) for c, w in centres) / total) for h in hotels
    ]
    return sorted(ranked, key=lambda r: (r.score, r.hotel.place_id))


def choose(
    trip: TripSpec,
    hotels: Sequence[Hotel],
    candidates_for: Callable[[Hotel], list[Candidate]],
    matrix: TravelMatrix,
    *,
    all_candidates: Sequence[Candidate],
    tier2: bool = True,
    max_hotels: int = 10,
    budget_seconds: float = 30,
    per_solve_seconds: float = 3,
) -> StayChoice:
    """Pick the hotel. `candidates_for(hotel)` gives the stops that hotel's budget allows."""
    ranking = rank_by_centroid(trip, hotels, all_candidates)
    if not tier2 or len(ranking) < 2:
        return StayChoice(ranking[0].hotel, 1, None, tuple(ranking))

    shortlist = [r.hotel for r in ranking[:max_hotels]]
    options = itinerary.SolveOptions(time_limit_seconds=per_solve_seconds, search="greedy")
    deadline = clock.monotonic() + budget_seconds
    evaluated = []
    for h in shortlist:
        remaining = deadline - clock.monotonic()
        if remaining <= 0:  # over budget: tier 1 stands
            return StayChoice(ranking[0].hotel, 1, None, tuple(ranking))
        limit = itinerary.SolveOptions(min(options.time_limit_seconds, remaining), options.search)
        try:
            evaluated.append((h, itinerary.solve(trip, h, candidates_for(h), matrix, limit)))
        except Exception:  # one hotel's failed solve shouldn't sink the choice
            continue
    usable = [(h, r) for h, r in evaluated if r.status in ("optimal", "feasible")]
    if not usable:
        return StayChoice(ranking[0].hotel, 1, None, tuple(ranking))
    order = {r.hotel.place_id: i for i, r in enumerate(ranking)}
    best_hotel, best = min(
        usable, key=lambda hr: (plan_score(hr[1], all_candidates, trip), order[hr[0].place_id])
    )
    return StayChoice(
        best_hotel,
        2,
        best,
        tuple(ranking),
        tuple(sorted(((h.place_id, r) for h, r in evaluated), key=lambda x: order[x[0]])),
    )


def plan_score(result: SolveResult, candidates: Sequence[Candidate], trip: TripSpec) -> int:
    """The router's objective, recomputed over every candidate: walking minutes, plus the drop
    penalty of each stop not visited, whether the router dropped it or the hotel's budget left it
    out. Lower is better."""
    visited = {stop.place_id for day in result.days for stop in day.stops}
    return result.travel_minutes + sum(
        itinerary.drop_penalty(c, trip) for c in candidates if c.place_id not in visited
    )


def metres(a: Location, b: Location) -> float:
    phi1, phi2 = math.radians(a.lat), math.radians(b.lat)
    dphi, dlambda = phi2 - phi1, math.radians(b.lon - a.lon)
    h = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))
