"""The plan format every evaluation arm produces, and the trip it was asked to plan.

Deliberately neutral, so a bare LLM can fill it in as JSON as easily as the full pipeline: a stop
needs only a name and clock times. `place_id` is optional, and present only when the producer
actually knows the database row; the checker resolves bare names itself, and a name it can't find
is a hallucinated place.

Times are local clock times in the trip's city. A visit that runs past midnight has a departure
earlier than its arrival (23:00-00:30).

A multi-city trip (decision 13) names its cities in order as `legs`; each day is checked against
the city it falls in, with its own hotel, and the plan lists the transfers between cities.
"""

import uuid
from datetime import date, time

from pydantic import BaseModel, Field


class PlannedStop(BaseModel):
    name: str
    place_id: uuid.UUID | None = None
    arrival: time
    departure: time
    cost_cents: int | None = Field(default=None, ge=0)  # per traveler, if the plan states one


class PlannedHotel(BaseModel):
    name: str
    place_id: uuid.UUID | None = None
    cost_cents_per_night: int | None = Field(default=None, ge=0)  # per room


class PlannedDay(BaseModel):
    date: date
    stops: list[PlannedStop] = []
    hotel: PlannedHotel | None = None  # the day's own hotel (multi-city); else the plan's


class PlannedTransfer(BaseModel):
    """Getting from one city to the next, on the next city's first day."""

    from_city: str  # cities.slug
    to_city: str
    date: date
    arrive: time  # local clock time in the city arrived at
    cost_cents: int | None = Field(default=None, ge=0)  # per traveler, if known


class Plan(BaseModel):
    hotel: PlannedHotel | None = None
    days: list[PlannedDay] = []
    transfers: list[PlannedTransfer] = []


class TripLeg(BaseModel):
    city: str  # a cities.slug
    nights: int = Field(ge=1)


class TripRequest(BaseModel):
    """What was asked for: the parts the checker holds a plan to. The full request format, with
    the free-text request and preferences, is the dataset's (eval/dataset.py). Everything after
    `travel_mode` is optional, and only checked when given."""

    city: str  # a cities.slug
    travelers: int = Field(default=1, ge=1)
    budget_cents: int | None = Field(default=None, ge=0)
    travel_mode: str = "walk"  # travel_times.mode
    start_date: date | None = None
    nights: int | None = Field(default=None, ge=1)  # one planned day per night, as the solver plans
    day_start: time | None = None
    day_end: time | None = None
    must_include: list[str] = []  # place names
    must_avoid: list[str] = []  # place names
    # A multi-city trip's cities in order, each with its nights; `city` is then the first one.
    legs: list[TripLeg] = []

    @property
    def cities(self) -> list[str]:
        return [leg.city for leg in self.legs] or [self.city]

    def city_on(self, day: date) -> str:
        """The city a date of the trip is spent in: its leg's, else the trip's one city."""
        if not self.legs or self.start_date is None:
            return self.city
        offset = day.toordinal() - self.start_date.toordinal()
        for leg in self.legs:
            if offset < leg.nights:
                return leg.city
            offset -= leg.nights
        return self.legs[-1].city

    @property
    def dates(self) -> list[date] | None:
        if self.start_date is None or self.nights is None:
            return None
        return [date.fromordinal(self.start_date.toordinal() + i) for i in range(self.nights)]
