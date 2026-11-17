"""Hand-built cities for solver tests, and an independent check that a plan obeys every rule.

Places sit on a small lat/lon grid around the French Quarter; walking times come from straight-line
distance at 80 m/min, so tests can reason about them.
"""

import math
from datetime import date, time

from backend.solvers.models import (
    DEFAULT_MEALS,
    Candidate,
    Hotel,
    Location,
    MealSlot,
    SolveResult,
    TimeWindow,
    TravelMatrix,
    TripSpec,
)

MON, TUE, WED = date(2027, 3, 1), date(2027, 3, 2), date(2027, 3, 3)
ORIGIN = Location(29.9575, -90.0630)  # Jackson Square
WALK_M_PER_MIN = 80


def at(east_m: float, north_m: float) -> Location:
    return Location(ORIGIN.lat + north_m / 111_000, ORIGIN.lon + east_m / 96_500)


def window(opens: str, closes: str, crosses: bool = False) -> TimeWindow:
    return TimeWindow.from_clock(time.fromisoformat(opens), time.fromisoformat(closes), crosses)


def every_day(
    *windows: TimeWindow, dates: tuple[date, ...] = (MON, TUE, WED)
) -> dict[date, tuple[TimeWindow, ...]]:
    return {d: tuple(windows) for d in dates}


ALL_DAY = every_day(window("08:00", "23:00"))


def place(
    pid: str,
    east_m: float = 0,
    north_m: float = 0,
    *,
    visit: int = 60,
    value: int = 50,
    price: int = 0,
    windows: dict[date, tuple[TimeWindow, ...]] | None = None,
    must: bool = False,
    meal: bool = False,
) -> Candidate:
    return Candidate(
        place_id=pid,
        name=pid.title(),
        location=at(east_m, north_m),
        visit_minutes=visit,
        value=value,
        price_minor=price,
        windows=ALL_DAY if windows is None else windows,
        must_include=must,
        meal=meal,
    )


def hotel(pid: str = "hotel", east_m: float = 0, north_m: float = 0, price: int = 0) -> Hotel:
    return Hotel(pid, pid.title(), at(east_m, north_m), price)


def straight_line_matrix(
    *points: Candidate | Hotel, blocked: frozenset[frozenset[str]] = frozenset()
) -> TravelMatrix:
    """Walking seconds between every pair; pairs in `blocked` have no route."""
    seconds = {}
    for a in points:
        for b in points:
            if a.place_id != b.place_id and frozenset((a.place_id, b.place_id)) not in blocked:
                seconds[(a.place_id, b.place_id)] = round(
                    metres(a.location, b.location) / WALK_M_PER_MIN * 60
                )
    return TravelMatrix(seconds)


def metres(a: Location, b: Location) -> float:
    dy = (a.lat - b.lat) * 111_000
    dx = (a.lon - b.lon) * 96_500
    return math.hypot(dx, dy)


def trip(
    *dates: date,
    start: str = "09:00",
    end: str = "22:00",
    budget: int | None = None,
    travelers: int = 1,
    meals: tuple[MealSlot, ...] = DEFAULT_MEALS,
    currency: str | None = "USD",
) -> TripSpec:
    def m(t: str) -> int:
        clock = time.fromisoformat(t)
        return clock.hour * 60 + clock.minute

    return TripSpec(dates or (MON,), m(start), m(end), travelers, budget, meals, currency)


def assert_valid(
    result: SolveResult, spec: TripSpec, candidates: list[Candidate], matrix: TravelMatrix
) -> None:
    """Every guarantee the spec makes about a plan, checked from scratch."""
    by_id = {c.place_id: c for c in candidates}
    seen: set[str] = set()
    meals_eaten: set[tuple[date, str]] = set()
    for day in result.days:
        now, here = spec.day_start, day.hotel_id
        walked = 0
        for stop in day.stops:
            c = by_id[stop.place_id]
            assert stop.place_id not in seen, f"{stop.place_id} visited twice"
            seen.add(stop.place_id)
            walk = matrix.minutes(here, stop.place_id)
            assert walk is not None, f"no route to {stop.place_id}"
            assert stop.travel_minutes_from_previous == walk
            assert stop.arrival >= now + walk, (
                f"{stop.place_id}: arrives before it could walk there"
            )
            assert stop.departure == stop.arrival + c.visit_minutes
            assert any(
                w.opens <= stop.arrival and stop.departure <= w.closes
                for w in c.windows.get(day.date, ())
            ), f"{stop.place_id} visited outside its hours on {day.date}"
            if c.meal and spec.meals:
                slot = next((m for m in spec.meals if m.name == stop.meal), None)
                assert slot is not None, f"{stop.place_id}: a meal outside every meal slot"
                assert slot.start <= stop.arrival and stop.departure <= slot.end, (
                    f"{stop.place_id}: {slot.name} runs outside its slot"
                )
                assert (day.date, slot.name) not in meals_eaten, f"two {slot.name}s on {day.date}"
                meals_eaten.add((day.date, slot.name))
            now, here, walked = stop.departure, stop.place_id, walked + walk
        back = matrix.minutes(here, day.hotel_id)
        assert back is not None and now + back <= spec.day_end, f"{day.date}: back after day_end"
        assert day.travel_minutes == walked + back
    if spec.budget_minor is not None and result.status in ("optimal", "feasible"):
        assert result.cost_minor <= spec.budget_minor
    planned = seen | {d.place_id for d in result.dropped}
    assert planned >= {c.place_id for c in candidates}, "a candidate is neither planned nor dropped"
