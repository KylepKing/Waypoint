"""Typical opening hours by kind of place, for a place whose hours no source could give (8b.5).

User decision (2026-11-17): such a place stays plannable at hours typical for its category, and
every stop planned this way is flagged "hours_unconfirmed" so the traveler checks it before going.
These hours are an assumption for one plan, never stored as the place's hours.

The windows are deliberately narrow: inside the hours most places of the kind keep in most
countries, so a visit planned in them is likely, not certain, to find the place open. They apply
every day of the week, since no source said which day it closes; that is part of what the flag
tells the traveler. Hotels have no opening hours to assume.
"""

from datetime import time

from backend.pipeline.parse_hours import TimeSpan, WeeklyRow

TYPICAL: dict[str, tuple[tuple[time, time], ...]] = {
    "attraction": ((time(10), time(17)),),
    "restaurant": ((time(12), time(14, 30)), (time(19), time(21, 30))),
    "venue": ((time(19), time(23)),),
}


def typical_weekly(category: str) -> list[WeeklyRow]:
    """Every weekday's typical windows for the category; empty for one with none (hotels)."""
    return [
        WeeklyRow(weekday, TimeSpan(opens, closes, False), None, None)
        for weekday in range(7)
        for opens, closes in TYPICAL.get(category, ())
    ]
