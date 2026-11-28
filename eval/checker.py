"""Scores a plan against the database, independent of the pipeline that produced it (spec:
Evaluation harness). Works for any city, any producer, any plan in eval/plan.py's format.

Violations (each makes the plan fail):

    hallucinated  a named place, or place_id, that isn't in the trip's city
    hours         a visit that starts or ends while the place is closed on that date
    travel        a gap between consecutive stops shorter than the real travel time, or visits
                  that overlap
    budget        a total cost (hotel nights plus stops, times travelers) above the budget
    constraint    the plan ignores what was asked: days that don't match the trip's dates, a stop
                  outside the requested day_start-day_end, a must-include place left out, or a
                  must-avoid place put in (each only when the request states it)

A multi-city trip (decision 13): each day's places are looked up in the city that day falls in,
with that day's hotel; transfers count toward the budget; and on a transfer's date no stop may
start before the traveler arrives (a travel violation).

The checker gives the benefit of the doubt only where the database can't settle it, and says so
in `unverified` rather than passing silently: a place with no recorded hours, a pair with no known
travel time, a cost nobody knows. A name that matches several places (a chain) passes a check if
any of them would.
"""

import itertools
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, time, timedelta
from typing import Literal

from backend.pipeline.parse_hours import effective_spans
from eval.plan import Plan, PlannedDay, PlannedStop, TripRequest
from eval.reference import PlaceFacts, Reference

DAY = 24 * 60
# Allowed shortfall against the real travel time, in minutes, for rounding in either source.
TRAVEL_TOLERANCE_MINUTES = 1.0

ViolationKind = Literal["hallucinated", "hours", "travel", "budget", "constraint"]
KINDS: tuple[ViolationKind, ...] = ("hallucinated", "hours", "travel", "budget", "constraint")


@dataclass(frozen=True)
class Violation:
    kind: ViolationKind
    detail: str
    day: date | None = None
    stop: str | None = None


@dataclass(frozen=True)
class Report:
    violations: tuple[Violation, ...]
    unverified: tuple[str, ...]
    daily_travel_minutes: dict[date, float | None] = field(default_factory=dict)
    cost_cents: int | None = None  # None when any part of the cost is unknown

    @property
    def passed(self) -> bool:
        return not self.violations

    def count(self, kind: ViolationKind) -> int:
        return sum(v.kind == kind for v in self.violations)

    def counts(self) -> dict[ViolationKind, int]:
        found = Counter(v.kind for v in self.violations)
        return {kind: found[kind] for kind in KINDS}


def check(plan: Plan, request: TripRequest, reference: Reference) -> Report:
    return _Checker(plan, request, reference).run()


@dataclass
class _Checker:
    plan: Plan
    request: TripRequest
    reference: Reference
    violations: list[Violation] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    _hotels: dict[tuple[str, str, uuid.UUID | None], list[PlaceFacts]] = field(default_factory=dict)

    def run(self) -> Report:
        hotels = {day.date: self._resolve_hotel(day) for day in self.plan.days}
        if self.plan.hotel is not None and not self.plan.days:
            self._resolve_hotel(None)
        days = [(day, [self._resolve(day, stop) for stop in day.stops]) for day in self.plan.days]
        ids = {p.id for _, stops in days for found in stops for p in found}
        ids |= {p.id for found in hotels.values() for p in found}
        self.reference.prefetch(sorted(ids, key=str), self.request.travel_mode)

        travel: dict[date, float | None] = {}
        for day, resolved in days:
            for stop, found, (start, end) in zip(
                day.stops, resolved, _timeline(day.stops), strict=True
            ):
                self._check_hours(day.date, stop, found, start, end)
            travel[day.date] = self._check_travel(day, resolved, hotels[day.date])
        self._check_arrivals()
        cost = self._check_budget(days, hotels)
        self._check_constraints(days)
        return Report(tuple(self.violations), tuple(self.unverified), travel, cost)

    def _check_arrivals(self) -> None:
        """On a transfer's date, nothing before the traveler arrives."""
        for t in self.plan.transfers:
            for day in self.plan.days:
                if day.date != t.date:
                    continue
                for stop in day.stops:
                    if stop.arrival < t.arrive:
                        self._violate(
                            "travel",
                            f"starts {stop.arrival:%H:%M}, before arriving from {t.from_city}"
                            f" at {t.arrive:%H:%M}",
                            day.date,
                            stop.name,
                        )

    # --- resolving names to places ---------------------------------------------------------------

    def _resolve(self, day: PlannedDay, stop: PlannedStop) -> list[PlaceFacts]:
        city = self.request.city_on(day.date)
        found = self._lookup(city, stop.name, stop.place_id)
        if not found:
            what = f"place_id {stop.place_id}" if stop.place_id else "no place by that name"
            self._violate("hallucinated", f"{what} in {city}", day.date, stop.name)
        return found

    def _resolve_hotel(self, day: PlannedDay | None) -> list[PlaceFacts]:
        """The day's hotel (its own, else the plan's), looked up in the day's city; each hotel is
        reported missing once."""
        hotel = (day.hotel if day is not None else None) or self.plan.hotel
        if hotel is None:
            return []
        city = self.request.city if day is None else self.request.city_on(day.date)
        key = (city, hotel.name, hotel.place_id)
        if key not in self._hotels:
            found = self._lookup(city, hotel.name, hotel.place_id)
            if not found:
                self._violate("hallucinated", f"hotel not found in {city}", None, hotel.name)
            self._hotels[key] = found
        return self._hotels[key]

    def _lookup(self, city: str, name: str, place_id: uuid.UUID | None) -> list[PlaceFacts]:
        if place_id is not None:
            place = self.reference.place(city, place_id)
            return [place] if place else []
        return self.reference.places_named(city, name)

    # --- hours ----------------------------------------------------------------------------------

    def _check_hours(
        self, day: date, stop: PlannedStop, found: list[PlaceFacts], start: int, end: int
    ) -> None:
        """`start`/`end` are minutes from the plan day's midnight; past 1440 is the next date."""
        if not found:
            return
        if any(p.has_hours and _open_throughout(p, day, start, end) for p in found):
            return
        if any(not p.has_hours for p in found):
            self.unverified.append(f"{day} {stop.name}: no opening hours on record")
            return
        on = day + timedelta(days=start // DAY)
        windows = "; ".join(_describe(found[0], on)) or "closed all day"
        self._violate(
            "hours",
            f"visit {stop.arrival:%H:%M}-{stop.departure:%H:%M}, open {windows}",
            day,
            stop.name,
        )

    # --- travel ---------------------------------------------------------------------------------

    def _check_travel(
        self, day: PlannedDay, resolved: list[list[PlaceFacts]], hotel: list[PlaceFacts]
    ) -> float | None:
        """Check each gap between consecutive stops; return the day's total travel, including the
        legs from and back to the hotel when the plan names one. None if any leg is unknown."""
        times = _timeline(day.stops)
        total: float | None = 0.0
        legs = list(zip(day.stops, resolved, times, strict=True))
        for (prev, prev_found, (_, prev_end)), (
            nxt,
            nxt_found,
            (nxt_start, _),
        ) in itertools.pairwise(legs):
            gap = nxt_start - prev_end
            if gap < 0:
                self._violate(
                    "travel", f"starts {-gap} min before {prev.name} ends", day.date, nxt.name
                )
            minutes = self._shortest(prev_found, nxt_found)
            if minutes is None:
                if prev_found and nxt_found:
                    self.unverified.append(f"{day.date} {prev.name} -> {nxt.name}: no travel time")
                total = None
                continue
            if gap >= 0 and gap + TRAVEL_TOLERANCE_MINUTES < minutes:
                self._violate(
                    "travel",
                    f"{gap} min to get from {prev.name}, real travel takes {minutes:.0f}",
                    day.date,
                    nxt.name,
                )
            total = None if total is None else total + minutes
        if hotel and resolved and total is not None:
            out, back = self._shortest(hotel, resolved[0]), self._shortest(resolved[-1], hotel)
            total = None if out is None or back is None else total + out + back
        return total

    def _shortest(self, a: list[PlaceFacts], b: list[PlaceFacts]) -> float | None:
        known = [
            m
            for x, y in itertools.product(a, b)
            if (m := self.reference.travel_minutes(x.id, y.id, self.request.travel_mode))
            is not None
        ]
        return min(known) if known else None

    # --- budget ---------------------------------------------------------------------------------

    def _check_budget(
        self,
        days: list[tuple[PlannedDay, list[list[PlaceFacts]]]],
        hotels: dict[date, list[PlaceFacts]],
    ) -> int | None:
        known, unknown = 0, []
        travelers = self.request.travelers
        for day in self.plan.days:  # each night at that day's hotel
            hotel = day.hotel or self.plan.hotel
            if hotel is None:
                continue
            per_night = hotel.cost_cents_per_night
            if per_night is None:
                per_night = _cheapest_price(hotels.get(day.date, []))
            if per_night is None:
                if f"hotel {hotel.name}" not in unknown:
                    unknown.append(f"hotel {hotel.name}")
            else:
                known += per_night
        for t in self.plan.transfers:
            if t.cost_cents is None:
                unknown.append(f"transfer {t.from_city} -> {t.to_city}")
            else:
                known += t.cost_cents * travelers
        for day, resolved in days:
            for stop, found in zip(day.stops, resolved, strict=True):
                price = stop.cost_cents if stop.cost_cents is not None else _cheapest_price(found)
                if price is None:
                    unknown.append(f"{day.date} {stop.name}")
                else:
                    known += price * travelers
        budget = self.request.budget_cents
        if budget is not None and known > budget:
            over = (known - budget) / 100
            self._violate("budget", f"costs at least ${known / 100:,.2f}, ${over:,.2f} over budget")
        elif budget is not None and unknown:
            self.unverified.append(f"cost unknown for: {', '.join(unknown)}")
        return None if unknown else known

    # --- what was asked for -----------------------------------------------------------------------

    def _check_constraints(self, days: list[tuple[PlannedDay, list[list[PlaceFacts]]]]) -> None:
        req = self.request
        planned = [day.date for day, _ in days]
        if (wanted := req.dates) is not None and planned != wanted:
            missing = [str(d) for d in wanted if d not in planned]
            extra = [str(d) for d in planned if d not in wanted]
            detail = "; ".join(
                part
                for part in (
                    f"missing {', '.join(missing)}" if missing else "",
                    f"outside the trip {', '.join(extra)}" if extra else "",
                    "days out of order" if not missing and not extra else "",
                )
                if part
            )
            self._violate("constraint", f"plan days don't match the trip: {detail}")

        if req.day_start is not None or req.day_end is not None:
            earliest = _minutes(req.day_start) if req.day_start else 0
            latest = _minutes(req.day_end) if req.day_end else DAY
            for day, _ in days:
                for stop, (start, end) in zip(day.stops, _timeline(day.stops), strict=True):
                    if start < earliest or end > latest:
                        self._violate(
                            "constraint",
                            f"{stop.arrival:%H:%M}-{stop.departure:%H:%M} is outside the requested"
                            f" day ({_clock(earliest)}-{_clock(latest)})",
                            day.date,
                            stop.name,
                        )

        visited = {p.id for _, resolved in days for found in resolved for p in found}
        for name in req.must_include:
            wanted_places = [
                p for city in req.cities for p in self.reference.places_named(city, name)
            ]
            if not wanted_places:
                self.unverified.append(f"must-include {name!r}: no such place to look for")
            elif not any(p.id in visited for p in wanted_places):
                self._violate("constraint", f"must-include {name!r} is not in the plan")
        for name in req.must_avoid:
            avoided = [p for city in req.cities for p in self.reference.places_named(city, name)]
            if not avoided:
                self.unverified.append(f"must-avoid {name!r}: no such place to look for")
            for day, resolved in days:
                for stop, found in zip(day.stops, resolved, strict=True):
                    if found and all(p in avoided for p in found):
                        self._violate(
                            "constraint", f"must-avoid {name!r} is in the plan", day.date, stop.name
                        )

    def _violate(
        self, kind: ViolationKind, detail: str, day: date | None = None, stop: str | None = None
    ) -> None:
        self.violations.append(Violation(kind, detail, day, stop))


# --- time helpers -------------------------------------------------------------------------------


def _clock(minutes: int) -> str:
    return f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute


def _duration(arrival: time, departure: time) -> int:
    """Visit length; a departure before the arrival means the visit ran past midnight."""
    return (_minutes(departure) - _minutes(arrival)) % DAY


def _timeline(stops: list[PlannedStop]) -> list[tuple[int, int]]:
    """(start, end) of each stop in minutes from the day's midnight, rolling past midnight when a
    clock time jumps back by more than 12 hours (23:30 then 00:30). A smaller jump back is an
    overlap, and stays one, so the travel check can flag it."""
    out: list[tuple[int, int]] = []
    offset = 0
    for stop in stops:
        start = _minutes(stop.arrival) + offset
        if out and start < out[-1][1] - DAY // 2:
            offset += DAY
            start += DAY
        out.append((start, start + _duration(stop.arrival, stop.departure)))
    return out


def _windows(place: PlaceFacts, day: date) -> list[tuple[int, int]]:
    """Open intervals on `day` in minutes from its midnight, including a window spilling over from
    the previous evening (a bar open 22:00-02:00 the night before is open 00:00-02:00 today)."""
    today = [
        (_minutes(s.opens), _minutes(s.closes) + (DAY if s.crosses_midnight else 0))
        for s in effective_spans(place.weekly, place.exceptions, day)
    ]
    spill = [
        (0, _minutes(s.closes))
        for s in effective_spans(place.weekly, place.exceptions, day - timedelta(days=1))
        if s.crosses_midnight
    ]
    return spill + today


def _open_throughout(place: PlaceFacts, day: date, start: int, end: int) -> bool:
    if start >= DAY:  # the stop is after midnight: it belongs to the next calendar day
        return _open_throughout(place, day + timedelta(days=1), start - DAY, end - DAY)
    return any(lo <= start and end <= hi for lo, hi in _windows(place, day))


def _describe(place: PlaceFacts, day: date) -> list[str]:
    return [
        f"{lo // 60 % 24:02d}:{lo % 60:02d}-{hi // 60 % 24:02d}:{hi % 60:02d}"
        for lo, hi in _windows(place, day)
    ]


def _cheapest_price(found: list[PlaceFacts]) -> int | None:
    prices = [p.price_cents for p in found if p.price_cents is not None]
    return min(prices) if prices else None
