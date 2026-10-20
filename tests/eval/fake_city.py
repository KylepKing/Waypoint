"""An invented city for checker tests: no real place, no real city, nothing New Orleans-specific.

`FakeReference` implements eval.reference.Reference over in-memory places and a travel-minute
table, so each test states exactly what the "database" knows.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, time

from backend.pipeline.parse_hours import ExceptionRow, TimeSpan, WeeklyRow
from eval.plan import Plan, PlannedDay, PlannedHotel, PlannedStop, TripRequest
from eval.reference import PlaceFacts, match_names

CITY = "testville"
MON, TUE = date(2031, 6, 2), date(2031, 6, 3)  # a Monday and a Tuesday


def t(clock: str) -> time:
    return time.fromisoformat(clock)


def hours(opens: str, closes: str, days: Sequence[int] = range(7)) -> tuple[WeeklyRow, ...]:
    """Weekly rows for these weekdays (0 = Monday); closing before opening runs past midnight."""
    span = TimeSpan(t(opens), t(closes), t(closes) <= t(opens))
    return tuple(WeeklyRow(d, span, None, None) for d in days)


def facts(
    name: str,
    weekly: tuple[WeeklyRow, ...] = (),
    price: int | None = 0,
    category: str = "attraction",
    exceptions: tuple[ExceptionRow, ...] = (),
) -> PlaceFacts:
    return PlaceFacts(
        uuid.uuid5(uuid.NAMESPACE_URL, name), name, category, price, weekly, exceptions
    )


ALL_DAY = hours("08:00", "23:00")


@dataclass
class FakeReference:
    places: list[PlaceFacts]
    minutes: dict[tuple[str, str], float] = field(default_factory=dict)  # by name, both directions
    other_cities: list[PlaceFacts] = field(default_factory=list)
    prefetched: list[uuid.UUID] = field(default_factory=list)

    def place(self, city: str, place_id: uuid.UUID) -> PlaceFacts | None:
        pool = self.places if city == CITY else []
        return next((p for p in pool if p.id == place_id), None)

    def places_named(self, city: str, name: str) -> list[PlaceFacts]:
        return match_names(name, self.places if city == CITY else [])

    def travel_minutes(self, origin: uuid.UUID, dest: uuid.UUID, mode: str) -> float | None:
        if origin == dest:
            return 0.0
        names = {p.id: p.name for p in self.places}
        a, b = names[origin], names[dest]
        return self.minutes.get((a, b), self.minutes.get((b, a)))

    def prefetch(self, place_ids: Sequence[uuid.UUID], mode: str) -> None:
        self.prefetched.extend(place_ids)


def stop(name: str, arrival: str, departure: str, **kw: object) -> PlannedStop:
    return PlannedStop(name=name, arrival=t(arrival), departure=t(departure), **kw)


def plan(*days: list[PlannedStop], hotel: PlannedHotel | None = None, start: date = MON) -> Plan:
    return Plan(
        hotel=hotel,
        days=[
            PlannedDay(date=date.fromordinal(start.toordinal() + i), stops=s)
            for i, s in enumerate(days)
        ],
    )


def request(budget: int | None = None, travelers: int = 1) -> TripRequest:
    return TripRequest(city=CITY, budget_cents=budget, travelers=travelers)
