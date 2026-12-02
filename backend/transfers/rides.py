"""A short ride inside a city (a taxi or rideshare), estimated from distance: for walks too long to
enjoy. Like the transfers between cities, an estimate, never a booking or a timetable.

A walk of more than LONG_WALK_MINUTES between two stops gets a ride estimate: shown as a tip, or,
when the traveler is willing to pay for rides, planned as the ride, with its fare in the budget.
Public transport routes need a timetable source (GTFS), which Waypoint doesn't have yet.
"""

import math
from dataclasses import dataclass
from decimal import Decimal

LONG_WALK_MINUTES = 15
DETOUR = 1.35  # road distance over the straight line
CITY_KMH = 22.0  # average speed in city traffic
PICKUP_MINUTES = 6  # waiting for the car, and getting out
FARE_BASE_USD = Decimal("3.50")
FARE_PER_KM_USD = Decimal("1.75")
# A typical ride, for holding fares back from the budget before the plan says which rides it needs.
TYPICAL_RIDE_KM = 3.0
RIDES_PER_DAY = 2


@dataclass(frozen=True)
class Ride:
    minutes: int
    price_usd: Decimal  # for the car, not per traveler


def ride(km: float) -> Ride:
    """A ride over `km` of straight-line distance."""
    road = km * DETOUR
    minutes = math.ceil(PICKUP_MINUTES + road / CITY_KMH * 60)
    price = (FARE_BASE_USD + FARE_PER_KM_USD * Decimal(str(round(road, 2)))).quantize(
        Decimal("0.01")
    )
    return Ride(minutes, price)


def km_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 6371 * 2 * math.asin(math.sqrt(h))
