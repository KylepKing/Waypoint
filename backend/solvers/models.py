"""Solver inputs and outputs: plain dataclasses, so solvers need no database, network or LLM.

Times inside the solvers are minutes since midnight of the day in question. A window may close
after 1440 when it runs past midnight ("22:00-02:00" is 1320..1560); a window spilling into the
morning from the previous day is ignored, which can only make a place look closed, never open.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, time
from itertools import pairwise
from typing import Literal

Minutes = int


def minutes_of(t: time) -> Minutes:
    return t.hour * 60 + t.minute


def clock(minutes: Minutes) -> time:
    """Minutes since midnight back to a clock time (wrapping past midnight)."""
    minutes %= 24 * 60
    return time(minutes // 60, minutes % 60)


@dataclass(frozen=True)
class TimeWindow:
    opens: Minutes
    closes: Minutes  # > 1440 when the window runs past midnight

    @classmethod
    def from_clock(cls, opens: time, closes: time, crosses_midnight: bool = False) -> "TimeWindow":
        end = minutes_of(closes) + (24 * 60 if crosses_midnight else 0)
        return cls(minutes_of(opens), end)


@dataclass(frozen=True)
class MealSlot:
    """A time of day a meal may happen in: the whole visit fits between start and end."""

    name: str
    start: Minutes
    end: Minutes


# Without the traveler's answer, a night holds at most this many bars (about three hours out).
DEFAULT_BARS_PER_NIGHT = 2
BAR_VISIT_MINUTES = 90

# At most one breakfast, one lunch and one dinner a day, so a plan never stacks restaurants back
# to back.
DEFAULT_MEALS = (
    MealSlot("breakfast", 8 * 60, 10 * 60 + 30),
    MealSlot("lunch", 11 * 60 + 30, 14 * 60 + 30),
    MealSlot("dinner", 17 * 60 + 30, 21 * 60 + 30),
)


@dataclass(frozen=True)
class Location:
    lat: float
    lon: float


@dataclass(frozen=True)
class Candidate:
    """A place the plan may visit. `windows` holds the effective opening hours per trip date
    (weekly hours with that date's exceptions applied); a date that is missing, or empty, is
    closed."""

    place_id: str
    name: str
    location: Location
    visit_minutes: Minutes  # the place's visit_min_minutes
    value: int  # interest match, 0-100; higher is more worth fitting in
    price_minor: int = 0  # estimated cost per traveler; 0 for free
    windows: Mapping[date, tuple[TimeWindow, ...]] = field(default_factory=dict)
    must_include: bool = False
    # A place to eat: visited only inside one of the trip's meal slots, at most one per slot a day.
    meal: bool = False
    # A bar, pub, nightclub or beer garden: only from dinner on, only on going-out nights, and at
    # most TripSpec.bars_on(day) a night.
    bar: bool = False


@dataclass(frozen=True)
class Hotel:
    place_id: str
    name: str
    location: Location
    price_minor_per_night: int = 0  # per room


@dataclass(frozen=True)
class TravelMatrix:
    """Walking seconds between place ids, as in travel_times. A missing pair is unroutable."""

    seconds: Mapping[tuple[str, str], int]

    def minutes(self, origin: str, dest: str) -> Minutes | None:
        if origin == dest:
            return 0
        s = self.seconds.get((origin, dest))
        return None if s is None else -(-s // 60)  # round up: never promise a faster walk


@dataclass(frozen=True)
class TripSpec:
    dates: tuple[date, ...]  # one entry per planned day
    day_start: Minutes = 9 * 60
    day_end: Minutes = 22 * 60
    travelers: int = 1
    budget_minor: int | None = None
    meals: tuple[MealSlot, ...] = DEFAULT_MEALS  # () turns the meal rule off
    # ISO 4217 of the budget and every price handed to the solvers: one currency, converted
    # before solving. None when nothing is priced.
    currency: str | None = None
    # A different window for some dates (decision 13): a multi-city trip's arrival day starts once
    # the traveler reaches the hotel. Every other date uses day_start..day_end.
    day_windows: Mapping[date, tuple[Minutes, Minutes]] = field(default_factory=dict)
    # Pace: at most this many stops a day, meals included (None: as many as fit).
    max_stops: int | None = None
    # Times kept free every day, (start, end): no visit overlaps them.
    free_blocks: tuple[tuple[Minutes, Minutes], ...] = ()
    # Going-out nights: date -> how many bars that night. Empty: up to DEFAULT_BARS_PER_NIGHT on any
    # night (the traveler wasn't asked). Bars start no earlier than `evening_from`.
    nightlife: Mapping[date, int] = field(default_factory=dict)
    evening_from: Minutes = 17 * 60 + 30

    def __post_init__(self) -> None:
        if not self.dates:
            raise ValueError("a trip needs at least one day")
        if not 0 <= self.day_start < self.day_end <= 24 * 60:
            raise ValueError("day_start must come before day_end, within one day")
        if any(not 0 <= a <= b <= 24 * 60 for a, b in self.day_windows.values()):
            raise ValueError("a date's window must start before it ends, within one day")
        if self.travelers < 1:
            raise ValueError("travelers must be at least 1")
        slots = sorted(self.meals, key=lambda m: m.start)
        if len({m.name for m in slots}) != len(slots) or any(m.start >= m.end for m in slots):
            raise ValueError("meal slots need unique names and must start before they end")
        if any(a.end > b.start for a, b in pairwise(slots)):
            raise ValueError("meal slots must not overlap")

    @property
    def nights(self) -> int:
        return len(self.dates)

    def window(self, day: date) -> tuple[Minutes, Minutes]:
        """When the traveler is out on `day`: its own window, else the trip's."""
        return self.day_windows.get(day, (self.day_start, self.day_end))

    def bars_on(self, day: date) -> int:
        """How many bars the night of `day` may hold."""
        if not self.nightlife:
            return DEFAULT_BARS_PER_NIGHT
        return self.nightlife.get(day, 0)


DropReason = Literal["closed", "no_room", "unreachable", "over_budget"]


@dataclass(frozen=True)
class PlannedStop:
    place_id: str
    arrival: Minutes  # when the visit starts
    departure: Minutes
    travel_minutes_from_previous: Minutes
    meal: str | None = None  # the meal slot this visit fills, for a place to eat


@dataclass(frozen=True)
class PlannedDay:
    date: date
    hotel_id: str
    stops: tuple[PlannedStop, ...]
    travel_minutes: Minutes  # including the walk back to the hotel


@dataclass(frozen=True)
class DroppedStop:
    place_id: str
    reason: DropReason


SolveStatus = Literal["optimal", "feasible", "infeasible", "timeout"]


@dataclass(frozen=True)
class SolveResult:
    """The spec's solver contract. Infeasibility is a normal result, not an exception:
    `binding_constraint` names what broke, for the explanation stage to put into words."""

    status: SolveStatus
    days: tuple[PlannedDay, ...]
    dropped: tuple[DroppedStop, ...]
    binding_constraint: str | None = None
    hotel_id: str | None = None
    cost_minor: int = 0
    solver: Literal["routing", "greedy"] = "routing"

    @property
    def travel_minutes(self) -> Minutes:
        return sum(day.travel_minutes for day in self.days)
