"""A transfer between two cities from distance alone (plan A8, v1): no network, always labeled an
estimate, like on-demand walking times.

Mode, by great-circle distance:
    under 40 km      car (a taxi or a hire car: no timetable is worth it)
    under 300 km     rail where the country has a good network, else bus
    300 to 800 km    rail where both countries have high-speed rail, else a flight
    over 800 km      a flight

Time is door to door: getting to the station or airport and out of it at the other end (the mode's
overhead), plus the route's length over the mode's typical speed. Ground routes are longer than the
straight line, so their distance is scaled by a detour factor. Price is per traveler: the route's
length times the mode's per-km rate (plus a flight's fixed part), scaled by the country's price
level. Water in between (a ferry) can't be seen from distance alone; that waits for v2's sources.
"""

import math
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

Mode = Literal["rail", "bus", "car", "ferry", "flight"]

SOURCE = "distance model"
CAR_KM = 40  # shorter than this: drive
GROUND_KM = 300  # shorter than this: ground transport
HIGH_SPEED_KM = 800  # shorter than this: high-speed rail where both ends have it

# Countries whose rail network serves most trips under GROUND_KM; elsewhere the bus does.
# Countries with high-speed lines between their main cities.
HIGH_SPEED_RAIL = frozenset(
    {"JP", "FR", "ES", "IT", "DE", "CN", "KR", "TW", "GB", "NL", "BE", "CH", "AT"}
)
# Countries whose rail network serves most trips under GROUND_KM; elsewhere the bus does.
RAIL_COUNTRIES = HIGH_SPEED_RAIL | {
    "LU", "DK", "SE", "NO", "FI", "PL", "CZ", "SK", "HU", "SI", "HR", "PT", "IE", "IN", "RU"
}  # fmt: skip


@dataclass(frozen=True)
class _Profile:
    speed_kmh: float
    overhead_minutes: int  # getting to the station or airport, waiting, getting out
    detour: float  # route length over the straight line
    usd_per_km: Decimal
    usd_fixed: Decimal = Decimal(0)


PROFILES: dict[str, _Profile] = {
    "car": _Profile(50, 10, 1.3, Decimal("0.20")),
    "bus": _Profile(60, 25, 1.3, Decimal("0.06")),
    "rail": _Profile(90, 25, 1.15, Decimal("0.10")),
    "ferry": _Profile(30, 45, 1.2, Decimal("0.15")),
    "flight": _Profile(700, 150, 1.0, Decimal("0.10"), Decimal(60)),
}
HIGH_SPEED = _Profile(200, 25, 1.15, Decimal("0.20"))
MINIMUM_USD = Decimal(2)

# How much transport costs against the United States (1.0). Countries not listed count as 1.0.
PRICE_LEVEL: dict[str, float] = {
    "CH": 1.5, "NO": 1.4, "IS": 1.4, "DK": 1.3, "GB": 1.2, "SE": 1.2, "FI": 1.2, "IE": 1.1,
    "NL": 1.1, "DE": 1.0, "FR": 1.0, "BE": 1.0, "AT": 1.0, "JP": 1.0, "AU": 1.0, "NZ": 1.0,
    "CA": 1.0, "IT": 0.9, "ES": 0.85, "KR": 0.8, "PT": 0.75, "TW": 0.7, "GR": 0.75, "CZ": 0.6,
    "PL": 0.55, "HU": 0.55, "HR": 0.7, "CN": 0.5, "MX": 0.5, "BR": 0.5, "TR": 0.4, "TH": 0.4,
    "MY": 0.4, "ID": 0.35, "VN": 0.35, "PH": 0.4, "IN": 0.25, "MA": 0.4, "EG": 0.3, "PE": 0.45,
}  # fmt: skip

DEFAULT_DEPART = {"ground": time(10, 0), "flight": time(11, 0)}


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    country: str  # ISO 3166-1 alpha-2


@dataclass(frozen=True)
class TransferEstimate:
    mode: Mode
    distance_km: float  # great-circle
    minutes: int  # door to door: getting to the station/airport, the ride, getting out
    price_usd: Decimal  # per traveler
    depart: time  # local clock time at the origin
    arrive: time  # local clock time at the destination (shifted by tz_shift_minutes)
    source: str = SOURCE
    arrives_next_day: bool = False  # `arrive` is the next day's clock time


def distance_km(a_lat: float, a_lon: float, b_lat: float, b_lon: float) -> float:
    """Great-circle distance (haversine), in km."""
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lon - a_lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


def choose_mode(km: float, a_country: str, b_country: str) -> Mode:
    """The mode a traveler would most likely take for this distance between these countries."""
    a, b = a_country.upper(), b_country.upper()
    if km < CAR_KM:
        return "car"
    if km < GROUND_KM:
        return "rail" if a in RAIL_COUNTRIES and b in RAIL_COUNTRIES else "bus"
    if km < HIGH_SPEED_KM and a in HIGH_SPEED_RAIL and b in HIGH_SPEED_RAIL:
        return "rail"
    return "flight"


def estimate(
    a: Point, b: Point, *, depart: time | None = None, tz_shift_minutes: int = 0
) -> TransferEstimate:
    """The transfer from `a` to `b`, leaving at `depart` (local time at `a`; by default 10:00 by
    ground, 11:00 by air). `tz_shift_minutes` is how far the destination's clock is ahead of the
    origin's, so `arrive` reads on the destination's clock."""
    km = distance_km(a.lat, a.lon, b.lat, b.lon)
    mode = choose_mode(km, a.country, b.country)
    profile = PROFILES[mode]
    if mode == "rail" and km >= GROUND_KM:
        profile = HIGH_SPEED
    route_km = km * profile.detour
    minutes = _round_up(profile.overhead_minutes + route_km / profile.speed_kmh * 60, 5)
    level = Decimal(str(PRICE_LEVEL.get(a.country.upper(), 1.0)))
    price = (profile.usd_fixed + profile.usd_per_km * Decimal(str(route_km))) * level
    price = max(MINIMUM_USD, price).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    leave = depart or default_depart(mode)
    plain = TransferEstimate(mode, round(km, 1), minutes, price, leave, leave)
    return at(plain, leave, tz_shift_minutes)


def at(est: TransferEstimate, depart: time, tz_shift_minutes: int = 0) -> TransferEstimate:
    """The same transfer leaving at `depart`, with its arrival on the destination's clock: for an
    estimate read back from storage, which keeps no times."""
    start = datetime.combine(date(2000, 1, 1), depart)
    end = start + timedelta(minutes=est.minutes + tz_shift_minutes)
    return replace(
        est,
        depart=depart,
        arrive=end.time().replace(second=0, microsecond=0),
        arrives_next_day=end.date() > start.date(),
    )


def default_depart(mode: Mode) -> time:
    return DEFAULT_DEPART["flight" if mode == "flight" else "ground"]


def _round_up(minutes: float, step: int) -> int:
    return max(step, math.ceil(minutes / step) * step)
