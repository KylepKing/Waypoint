"""The plan format every evaluation arm produces, and the trip it was asked to plan.

Deliberately neutral, so a bare LLM can fill it in as JSON as easily as the full pipeline: a stop
needs only a name and clock times. `place_id` is optional, and present only when the producer
actually knows the database row; the checker resolves bare names itself, and a name it can't find
is a hallucinated place.

Times are local clock times in the trip's city. A visit that runs past midnight has a departure
earlier than its arrival (23:00-00:30).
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


class Plan(BaseModel):
    hotel: PlannedHotel | None = None
    days: list[PlannedDay] = []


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

    @property
    def dates(self) -> list[date] | None:
        if self.start_date is None or self.nights is None:
            return None
        return [date.fromordinal(self.start_date.toordinal() + i) for i in range(self.nights)]
