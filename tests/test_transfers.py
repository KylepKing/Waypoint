"""The distance model for transfers between cities (plan A8, v1): the mode by distance, sane
times and prices, and arrival on the destination's clock. No network, no database."""

from datetime import time
from decimal import Decimal

import pytest

from backend.transfers.estimate import Point, at, choose_mode, estimate

TOKYO = Point(35.68, 139.69, "JP")
KYOTO = Point(35.01, 135.77, "JP")
OSAKA = Point(34.69, 135.50, "JP")
NARA = Point(34.68, 135.80, "JP")
SAPPORO = Point(43.06, 141.35, "JP")


@pytest.mark.parametrize(
    ("km", "a", "b", "mode"),
    [
        (25, "JP", "JP", "car"),
        (150, "JP", "JP", "rail"),
        (150, "US", "US", "bus"),
        (500, "FR", "ES", "rail"),
        (500, "US", "US", "flight"),
        (500, "FR", "PT", "flight"),
        (1200, "JP", "JP", "flight"),
    ],
)
def test_mode_by_distance(km: float, a: str, b: str, mode: str) -> None:
    assert choose_mode(km, a, b) == mode


def test_times_and_prices_are_plausible() -> None:
    tokyo_kyoto = estimate(TOKYO, KYOTO)  # the shinkansen: about 2 h 15 plus getting there
    assert tokyo_kyoto.mode == "rail"
    assert 120 <= tokyo_kyoto.minutes <= 200
    assert Decimal(60) <= tokyo_kyoto.price_usd <= Decimal(130)
    assert tokyo_kyoto.depart == time(10, 0)
    assert tokyo_kyoto.source == "distance model"

    sapporo = estimate(TOKYO, SAPPORO)
    assert sapporo.mode == "flight"
    assert sapporo.depart == time(11, 0)
    assert sapporo.minutes > tokyo_kyoto.minutes
    assert estimate(OSAKA, NARA).minutes <= 60  # a day trip


def test_arrival_on_the_destination_clock() -> None:
    est = estimate(TOKYO, KYOTO, depart=time(22, 30), tz_shift_minutes=60)
    assert est.depart == time(22, 30)
    assert est.arrives_next_day
    later = at(est, time(9, 0), tz_shift_minutes=-60)
    assert not later.arrives_next_day
    assert later.arrive.hour * 60 + later.arrive.minute == 9 * 60 + est.minutes - 60
