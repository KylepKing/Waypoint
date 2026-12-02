from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from backend.retrieval.candidates import (
    NEUTRAL_VALUE,
    TripRequestParts,
    _values,
    build,
    long_legs,
)
from backend.retrieval.queries import PlaceHit
from backend.solvers.models import PlannedDay, PlannedStop, SolveResult
from backend.transfers.transit import TransitRoute


def hit(pid: str, similarity: float | None) -> PlaceHit:
    return PlaceHit(pid, pid, "venue", 0, 0, similarity, None, None, 60, 90, None)


def test_values_scale_similarity_within_the_set() -> None:
    values = _values([hit("a", 0.62), hit("b", 0.50), hit("c", 0.44), hit("d", None)])
    assert values == {"a": 100, "b": 33, "c": 0, "d": NEUTRAL_VALUE}


def test_values_when_every_score_is_equal() -> None:
    assert _values([hit("a", 0.5), hit("b", 0.5)]) == {"a": 100, "b": 100}


def test_trip_spec_from_request_parts() -> None:
    parts = TripRequestParts(
        dates=(date(2031, 1, 1),), day_start=time(8, 30), day_end=time(20), budget_minor=5000
    )
    spec = parts.trip_spec()
    assert (spec.day_start, spec.day_end, spec.budget_minor) == (510, 1200, 5000)


class _Repo:
    """Two places 3 km apart: a 40-minute walk."""

    def hours(self, ids: Any) -> dict[str, Any]:
        return {}

    def travel_seconds(self, ids: Any, mode: str) -> dict[tuple[str, str], int]:
        return {("h", "far"): 2400, ("far", "h"): 2400}

    def unrouted(self, ids: Any) -> set[str]:
        return set()


def at(pid: str, lat: float, category: str = "venue") -> PlaceHit:
    return PlaceHit(pid, pid, category, lat, 0, 0.5, None, None, 60, 90, None)


def test_a_long_walk_becomes_a_ride_when_the_traveler_pays_for_rides() -> None:
    day = date(2031, 1, 1)
    hotel, far = at("h", 0.0, "hotel"), at("far", 0.027)  # 3 km north
    plan = SolveResult(
        "feasible", (PlannedDay(day, "h", (PlannedStop("far", 600, 660, 40),), 80),), ()
    )
    walking = build(_Repo(), TripRequestParts(dates=(day,)), [far], [hotel], lambda ids: None)  # type: ignore[arg-type]
    assert walking.matrix.minutes("h", "far") == 40
    tip = long_legs(walking, plan)[(day, "far")]
    assert tip.mode == "walk" and tip.ride is not None and tip.ride.minutes < 40  # taxi offered

    parts = TripRequestParts(dates=(day,), rides=True, budget_minor=100_000, currency="USD")
    riding = build(_Repo(), parts, [far], [hotel], lambda ids: None)  # type: ignore[arg-type]
    assert riding.matrix.minutes("h", "far") == riding.rides[("h", "far")].minutes
    assert riding.trip.budget_minor is not None and riding.trip.budget_minor < 100_000
    assert long_legs(riding, plan)[(day, "far")].mode == "ride"

    # Public transport that arrives on time is offered for the walk, and taken instead of a ride.
    bus = TransitRoute(datetime(2031, 1, 1, 9, 30), 25, "Bus 5", Decimal("1.25"), "USD", "Metro")
    seen: list[int] = []

    def transit(a: Any, b: Any, on: date, arrive: int) -> tuple[TransitRoute, int]:
        seen.append(arrive)
        return bus, 9 * 60 + 30

    offered = long_legs(walking, plan, transit)[(day, "far")]
    assert (offered.mode, offered.transit) == ("walk", bus) and seen == [600]
    assert long_legs(riding, plan, transit)[(day, "far")].mode == "transit"
    too_early = long_legs(riding, plan, lambda *a: (bus, 8 * 60))[(day, "far")]
    assert too_early.mode == "ride" and too_early.transit is None  # leaves before the day starts
