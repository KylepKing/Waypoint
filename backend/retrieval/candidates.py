"""Turn retrieved places into the solver's input: candidates with each trip date's opening hours,
hotels, and a travel-time matrix. The bridge between retrieval (Phase 5) and the solvers (Phase 3),
and what the agent's `solve_itinerary` tool will call (Phase 6). Works for any city.

Interest value: a candidate's similarity to the queries that found it, scaled to 0-100 within this
candidate set, so the best match is 100 and the weakest 0 whatever the embedding model's absolute
range. Places found by a spatial search alone (no text) get the middle value.

Currency (decision 9): places' prices are in their city's currency (`prices_in`); when the
request's currency (the budget's) differs, every price is converted into it with `rates` before
solving, so the solvers compare one currency.

Known gap: OSM rarely has prices, so an unknown price counts as 0 and the budget can only hold the
hotel and the prices that are known. The checker reports unknown costs as unverified.
"""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, time
from typing import Literal

from backend.money import Money
from backend.pipeline.matrix import OsrmUnavailable
from backend.pipeline.parse_hours import effective_spans
from backend.rates import RatesUnavailable, RateTable
from backend.retrieval.queries import PlaceHit
from backend.retrieval.repository import PlaceHours, PlaceRepository
from backend.retrieval.typical_hours import typical_weekly
from backend.solvers.models import (
    BAR_VISIT_MINUTES,
    DEFAULT_MEALS,
    Candidate,
    Hotel,
    Location,
    MealSlot,
    Minutes,
    SolveResult,
    TimeWindow,
    TravelMatrix,
    TripSpec,
    minutes_of,
)
from backend.transfers.rides import (
    LONG_WALK_MINUTES,
    RIDES_PER_DAY,
    TYPICAL_RIDE_KM,
    Ride,
    km_between,
    ride,
)
from backend.transfers.transit import TransitRoute

NEUTRAL_VALUE = 50
MEAL_CATEGORIES = frozenset({"restaurant"})
# Estimated walking times when OSRM is down: straight-line distance stretched for street layouts,
# at an unhurried walking pace. Held in memory for the one plan, never stored as real times.
DETOUR_FACTOR = 1.3
WALK_METRES_PER_MINUTE = 80


@dataclass(frozen=True)
class TripRequestParts:
    """What the solver needs from the request, independent of how it was parsed."""

    dates: tuple[date, ...]
    day_start: time = time(9, 0)
    day_end: time = time(22, 0)
    travelers: int = 1
    budget_minor: int | None = None
    currency: str | None = None  # of the budget, and of every price the solvers see
    prices_in: str | None = None  # what the places' own prices are in (their city's currency)
    rates: RateTable | None = None  # to convert prices_in -> currency when they differ
    must_include: frozenset[str] = frozenset()  # place ids
    meals: tuple[MealSlot, ...] = DEFAULT_MEALS
    # Dates with their own window (a multi-city trip's arrival day), as clock times.
    day_windows: tuple[tuple[date, time, time], ...] = ()
    max_stops: int | None = None  # pace: stops a day, meals included
    free_blocks: tuple[tuple[time, time], ...] = ()  # kept free every day
    nightlife: tuple[tuple[date, int], ...] = ()  # going-out nights and their bars; () any night
    # Willing to pay for rides: a walk over LONG_WALK_MINUTES is planned as a ride when faster.
    rides: bool = False

    def price(self, minor: int | None) -> int:
        """A place's price in the request's currency; unknown counts as 0."""
        if not minor:
            return 0
        if self.currency is None or self.prices_in is None or self.currency == self.prices_in:
            return minor
        if self.rates is None:
            raise RatesUnavailable(f"no rates to convert {self.prices_in} into {self.currency}")
        return self.rates.convert(Money(minor, self.prices_in), self.currency).minor

    def trip_spec(self) -> TripSpec:
        return TripSpec(
            dates=self.dates,
            day_start=minutes_of(self.day_start),
            day_end=minutes_of(self.day_end),
            travelers=self.travelers,
            budget_minor=self.budget_minor,
            currency=self.currency,
            meals=self.meals,
            day_windows={d: (minutes_of(a), minutes_of(b)) for d, a, b in self.day_windows},
            max_stops=self.max_stops,
            free_blocks=tuple((minutes_of(a), minutes_of(b)) for a, b in self.free_blocks),
            nightlife=dict(self.nightlife),
        )


@dataclass(frozen=True)
class SolverInput:
    trip: TripSpec
    candidates: list[Candidate]
    hotels: list[Hotel]
    matrix: TravelMatrix
    reasons: dict[str, tuple[str, ...]]  # place id -> why it was retrieved, for the explanation
    travel_estimated: bool = False  # OSRM was unavailable: missing pairs are straight-line guesses
    # The city has no walking graph (built on demand, decision 8): its pairs are straight-line
    # guesses by design. Not a failure, but the plan must say its times are estimates.
    travel_unrouted: bool = False
    # Stops with no hours from any source, given typical hours for their kind of place (8b.5):
    # each one planned must be flagged hours_unconfirmed.
    hours_assumed: frozenset[str] = frozenset()
    trip_rides: bool = False  # the traveler pays for rides (and public transport)
    # Pairs planned as a ride instead of a long walk (the traveler pays for rides): their estimate.
    rides: dict[tuple[str, str], Ride] = field(default_factory=dict)


EnsureTravelTimes = Callable[[Sequence[str]], object]


def build(
    repo: PlaceRepository,
    request: TripRequestParts,
    stops: Sequence[PlaceHit],
    hotels: Sequence[PlaceHit],
    ensure_travel_times: EnsureTravelTimes,
    mode: str = "walk",
) -> SolverInput:
    """Solver input for these retrieved stops and hotels.

    `ensure_travel_times(ids)` makes sure every pair among the ids has a stored travel time (the
    pipeline's OSRM-backed matrix builder in production); it runs once, for stops and hotels
    together, before the matrix is read. If it raises OsrmUnavailable, the pairs it couldn't
    store are estimated from straight-line distance and the input says so (`travel_estimated`).
    Pairs in a city with no walking graph are estimated the same way, by design
    (`travel_unrouted`)."""
    stops = [h for h in stops if h.category != "hotel"]
    ids = list(dict.fromkeys([h.id for h in stops] + [h.id for h in hotels]))
    try:
        ensure_travel_times(ids)
        estimated = False
    except OsrmUnavailable:
        estimated = True
    hours = repo.hours([h.id for h in stops])
    values = _values(stops)

    candidates = []
    assumed: set[str] = set()
    for hit in stops:
        place_hours = hours.get(hit.id)
        if _no_hours_on(place_hours, request.dates):
            exceptions = place_hours.exceptions if place_hours else []
            place_hours = PlaceHours(typical_weekly(hit.category), list(exceptions))
            assumed.add(hit.id)
        windows = (
            {
                day: tuple(
                    TimeWindow.from_clock(s.opens, s.closes, s.crosses_midnight)
                    for s in effective_spans(place_hours.weekly, place_hours.exceptions, day)
                )
                for day in request.dates
            }
            if place_hours
            else {}
        )
        candidates.append(
            Candidate(
                place_id=hit.id,
                name=hit.name,
                location=Location(hit.lat, hit.lon),
                visit_minutes=BAR_VISIT_MINUTES if hit.bar else hit.visit_min_minutes,
                value=values[hit.id],
                price_minor=request.price(hit.price_minor),
                windows=windows,
                must_include=hit.id in request.must_include,
                meal=hit.category in MEAL_CATEGORIES,
                bar=hit.bar,
            )
        )
    seconds = dict(repo.travel_seconds(ids, mode))
    unrouted = False
    if estimated:  # stored (real) times still win where there are any
        seconds = {**estimate_walking_seconds([*stops, *hotels]), **seconds}
    elif any((a, b) not in seconds for a in ids for b in ids if a != b):
        no_graph = repo.unrouted(ids)
        guesses = {
            pair: s
            for pair, s in estimate_walking_seconds([*stops, *hotels]).items()
            if pair not in seconds and (pair[0] in no_graph or pair[1] in no_graph)
        }
        seconds = {**seconds, **guesses}
        unrouted = bool(guesses)
    rides: dict[tuple[str, str], Ride] = {}
    if request.rides:  # a long walk becomes a ride where that's faster
        where = {h.id: (h.lat, h.lon) for h in [*stops, *hotels]}
        for (a, b), walk in list(seconds.items()):
            if walk <= LONG_WALK_MINUTES * 60 or a not in where or b not in where:
                continue
            option = ride(km_between(*where[a], *where[b]))
            if option.minutes * 60 < walk:
                seconds[(a, b)] = option.minutes * 60
                rides[(a, b)] = option
    trip = request.trip_spec()
    if request.rides and trip.budget_minor is not None:
        trip = replace(trip, budget_minor=max(0, trip.budget_minor - ride_allowance(request)))
    return SolverInput(
        trip=trip,
        candidates=candidates,
        hotels=[
            Hotel(h.id, h.name, Location(h.lat, h.lon), request.price(h.price_minor))
            for h in hotels
        ],
        matrix=TravelMatrix(seconds),
        reasons={h.id: h.reasons for h in [*stops, *hotels]},
        travel_estimated=estimated,
        travel_unrouted=unrouted,
        hours_assumed=frozenset(assumed),
        rides=rides,
        trip_rides=request.rides,
    )


def ride_allowance(request: TripRequestParts) -> int:
    """What a trip with rides holds back from its budget for them, in the budget's currency: a
    few typical rides a day. The plan's own rides are priced once it's made."""
    usd = ride(TYPICAL_RIDE_KM).price_usd * RIDES_PER_DAY * len(request.dates)
    cents = Money(int(usd * 100), "USD")
    if request.currency in (None, "USD"):
        return cents.minor
    if request.rates is None or not request.rates.can_convert("USD", request.currency):
        return 0  # no way to price it: the plan says what its rides cost instead
    return request.rates.convert(cents, request.currency).minor


@dataclass(frozen=True)
class LongLeg:
    """The way to a stop when walking there takes more than LONG_WALK_MINUTES (or the plan takes a
    ride there): how the plan gets there, and the other ways offered."""

    mode: Literal["walk", "ride", "transit"]
    ride: Ride | None = None  # a taxi or rideshare estimate: taken, or offered
    transit: TransitRoute | None = None  # public transport that arrives in time: taken, or offered


# (from, to, day, arrival minute) -> a public transport route arriving by then, with the minute
# (local) it leaves at; None when there's none.
TransitLookup = Callable[[Location, Location, date, Minutes], tuple[TransitRoute, Minutes] | None]


def long_legs(
    si: SolverInput, result: SolveResult, transit: TransitLookup | None = None
) -> dict[tuple[date, str], LongLeg]:
    """Each planned stop reached by a long walk or a planned ride, by (day, stop id).

    Public transport that still arrives on time is offered for a long walk, and taken instead of
    a planned ride (it's cheaper). A planned ride stays when no transit fits; a long walk keeps its
    taxi estimate as a tip."""
    where = {c.place_id: c.location for c in si.candidates}
    where.update({h.place_id: h.location for h in si.hotels})
    out: dict[tuple[date, str], LongLeg] = {}
    for day in result.days:
        previous, free_from = day.hotel_id, si.trip.window(day.date)[0]
        for stop in day.stops:
            pair = (previous, stop.place_id)
            walk = stop.travel_minutes_from_previous
            known = previous in where and stop.place_id in where
            if known and (pair in si.rides or walk > LONG_WALK_MINUTES):
                a, b = where[previous], where[stop.place_id]
                taxi = si.rides.get(pair) or ride(km_between(a.lat, a.lon, b.lat, b.lon))
                found = None if transit is None else transit(a, b, day.date, stop.arrival)
                bus = found[0] if found is not None and found[1] >= free_from else None
                if pair in si.rides:
                    out[(day.date, stop.place_id)] = LongLeg(
                        "transit" if bus else "ride", taxi, bus
                    )
                elif bus is not None and bus.minutes < walk:
                    out[(day.date, stop.place_id)] = LongLeg(
                        "transit" if si.trip_rides else "walk",
                        taxi if taxi.minutes < walk else None,
                        bus,
                    )
                elif taxi.minutes < walk:
                    out[(day.date, stop.place_id)] = LongLeg("walk", taxi)
            previous, free_from = stop.place_id, stop.departure
    return out


def _no_hours_on(hours: PlaceHours | None, dates: Sequence[date]) -> bool:
    """No weekly hours from any source, and no dated exception settling every trip date."""
    if hours is not None and hours.weekly:
        return False
    settled = {e.day for e in hours.exceptions} if hours else set()
    return not set(dates) <= settled


def estimate_walking_seconds(places: Sequence[PlaceHit]) -> dict[tuple[str, str], int]:
    """Every ordered pair's walking time, guessed from straight-line distance."""
    out = {}
    for a in places:
        for b in places:
            if a.id != b.id:
                metres = _metres(a.lat, a.lon, b.lat, b.lon) * DETOUR_FACTOR
                out[(a.id, b.id)] = round(metres / WALK_METRES_PER_MINUTE * 60)
    return out


def _metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def _values(hits: Sequence[PlaceHit]) -> dict[str, int]:
    """A similarity that isn't a number (a query with no meaning to embed) counts as none."""
    known = {
        h.id: h.similarity for h in hits if h.similarity is not None and math.isfinite(h.similarity)
    }
    lo, hi = (min(known.values()), max(known.values())) if known else (0.0, 0.0)
    values = {}
    for h in hits:
        similarity = known.get(h.id)
        if similarity is None:
            values[h.id] = NEUTRAL_VALUE
        elif hi - lo < 1e-9:
            values[h.id] = 100
        else:
            values[h.id] = round(100 * (similarity - lo) / (hi - lo))
    return values
