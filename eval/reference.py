"""What the checker needs to know about the world, behind one small interface.

`Reference` answers three questions: which places in a city go by this name, what are a place's
hours and price, and how long is the trip between two places. `DbReference` answers them from the
database (and OSRM, for travel times not yet cached); tests use an in-memory one. Nothing here
knows which pipeline produced the plan being checked, or which city it is in.
"""

import contextlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import psycopg

from backend.names import name_score
from backend.pipeline.parse_hours import ExceptionRow, TimeSpan, WeeklyRow

# A plan's name for a place matches a database name at this score or above (backend/names.py):
# the same words in any order, with spelling slips, or a 2+ word name inside a longer one.
NAME_MATCH_MIN_SCORE = 90


@dataclass(frozen=True)
class PlaceFacts:
    id: uuid.UUID
    name: str
    category: str
    price_cents: int | None
    weekly: tuple[WeeklyRow, ...] = ()
    exceptions: tuple[ExceptionRow, ...] = ()

    @property
    def has_hours(self) -> bool:
        return bool(self.weekly)


class Reference(Protocol):
    def place(self, city: str, place_id: uuid.UUID) -> PlaceFacts | None:
        """The place, if it exists and is in this city."""
        ...

    def places_named(self, city: str, name: str) -> list[PlaceFacts]:
        """Every place in the city a plan could mean by this name. Several for a chain."""
        ...

    def travel_minutes(self, origin: uuid.UUID, dest: uuid.UUID, mode: str) -> float | None:
        """Real travel time, or None if it can't be had (no route, or no router for the mode)."""
        ...

    def prefetch(self, place_ids: Sequence[uuid.UUID], mode: str) -> None:
        """Optional: make travel times between these places available in one go."""
        ...


def match_names(name: str, places: Sequence[PlaceFacts]) -> list[PlaceFacts]:
    """The places whose name matches `name` well enough, best first."""
    scored = [(name_score(name, p.name), p) for p in places]
    best = [(s, p) for s, p in scored if s >= NAME_MATCH_MIN_SCORE]
    return [p for _, p in sorted(best, key=lambda sp: (-sp[0], str(sp[1].id)))]


@dataclass
class DbReference:
    """Reads the database. With `fill_travel_times`, missing walking times are fetched from OSRM
    and cached in travel_times, the same way the pipeline fills them."""

    conn: psycopg.Connection[Any]
    fill_travel_times: bool = True
    _city_places: dict[str, list[PlaceFacts]] = field(default_factory=dict)

    def place(self, city: str, place_id: uuid.UUID) -> PlaceFacts | None:
        return next((p for p in self._places(city) if p.id == place_id), None)

    def places_named(self, city: str, name: str) -> list[PlaceFacts]:
        return match_names(name, self._places(city))

    def travel_minutes(self, origin: uuid.UUID, dest: uuid.UUID, mode: str) -> float | None:
        if origin == dest:
            return 0.0
        row = self.conn.execute(
            "SELECT seconds FROM travel_times WHERE origin_id = %s AND dest_id = %s AND mode = %s",
            (origin, dest, mode),
        ).fetchone()
        if row is None and self.fill_travel_times and mode == "walk":
            self.prefetch([origin, dest], mode)
            row = self.conn.execute(
                "SELECT seconds FROM travel_times"
                " WHERE origin_id = %s AND dest_id = %s AND mode = %s",
                (origin, dest, mode),
            ).fetchone()
        return None if row is None else row[0] / 60

    def prefetch(self, place_ids: Sequence[uuid.UUID], mode: str) -> None:
        if self.fill_travel_times and mode == "walk":
            # needs OSRM; import lazily
            from backend.pipeline.matrix import OsrmUnavailable, ensure_walking_times

            # What couldn't be routed stays unknown, and the checker reports it as unverified.
            try:
                with contextlib.suppress(OsrmUnavailable):
                    ensure_walking_times(self.conn, place_ids)
            finally:
                # Committed at once: uncommitted rows stay locked, and the planner (another
                # connection in the same run) waits on them forever when it needs the same pairs.
                self.conn.commit()

    def _places(self, city: str) -> list[PlaceFacts]:
        if city not in self._city_places:
            self._city_places[city] = self._load(city)
        return self._city_places[city]

    def _load(self, city: str) -> list[PlaceFacts]:
        rows = self.conn.execute(
            "SELECT p.id, p.name, p.category, p.price_minor FROM places p"
            " JOIN cities c ON c.id = p.city_id WHERE c.slug = %s",
            (city,),
        ).fetchall()
        weekly: dict[uuid.UUID, list[WeeklyRow]] = {}
        for pid, wd, opens, closes, crosses, vf, vt in self.conn.execute(
            "SELECT h.place_id, h.weekday, h.opens, h.closes, h.crosses_midnight, h.valid_from,"
            " h.valid_to FROM opening_hours h JOIN places p ON p.id = h.place_id"
            " JOIN cities c ON c.id = p.city_id WHERE c.slug = %s",
            (city,),
        ):
            weekly.setdefault(pid, []).append(
                WeeklyRow(wd, TimeSpan(opens, closes, crosses), vf, vt)
            )
        exceptions: dict[uuid.UUID, list[ExceptionRow]] = {}
        for pid, day, closed, opens, closes, crosses in self.conn.execute(
            "SELECT e.place_id, e.exception_date, e.is_closed, e.opens, e.closes,"
            " e.crosses_midnight FROM opening_hours_exceptions e"
            " JOIN places p ON p.id = e.place_id JOIN cities c ON c.id = p.city_id"
            " WHERE c.slug = %s",
            (city,),
        ):
            span = None if closed else TimeSpan(opens, closes, crosses)
            exceptions.setdefault(pid, []).append(ExceptionRow(day, span))
        return [
            PlaceFacts(
                pid,
                name,
                category,
                price,
                tuple(weekly.get(pid, ())),
                tuple(exceptions.get(pid, ())),
            )
            for pid, name, category, price in rows
        ]
