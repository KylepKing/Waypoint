"""Multi-city constraints (decision 13): legs from the parse stage and the trip card, nights
shared out, chosen cities ordered for the shortest travel, "N days", and a date's own window."""

from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from backend.harness.constraints import TripConstraints, days_rule, to_constraints
from backend.harness.legs import from_card, with_chosen
from backend.retrieval.repository import CatalogPoint
from backend.solvers.models import Candidate, Location, TimeWindow, TripSpec
from backend.solvers.schedule import start_intervals

LEG: dict[str, Any] = {"region": None, "country": "JP", "must_include": [], "must_avoid": []}
V5 = {
    "status": "ok",
    "question": "",
    "legs": [{**LEG, "city": "Tokyo", "nights": 4}, {**LEG, "city": "Kyoto", "nights": None}],
    "open_slots": {"min": 1, "max": 2},
    "start_date": "2031-03-04",
    "nights": 9,
    "travelers": 2,
    "budget_amount": None,
    "budget_currency": None,
    "interests": ["temples"],
    "lodging_prefs": [],
    "day_start": "09:00",
    "day_end": "22:00",
}


def test_the_parse_stage_gives_legs_and_open_slots() -> None:
    c = to_constraints(V5)
    assert [(leg.city, leg.nights) for leg in c.legs] == [("Tokyo", 4), ("Kyoto", None)]
    assert c.city == "Tokyo" and c.country == "JP"  # the first leg, for one-city code
    assert c.open_slots is not None and (c.open_slots.min, c.open_slots.max) == (1, 2)
    assert c.multi_city
    assert c.leg_nights(extra=1) == [4, 3]  # Kyoto and one suggestion share the other 5


def test_a_one_city_trip_is_one_leg() -> None:
    c = TripConstraints(city="Lisbon", start_date=date(2031, 3, 4), nights=3)
    assert [(leg.city, leg.nights) for leg in c.legs] == [("Lisbon", 3)]
    assert not c.multi_city


def test_legs_must_fit_the_trip() -> None:
    with pytest.raises(ValidationError):
        to_constraints({**V5, "open_slots": None, "nights": 3})  # 4 nights given, 3 in all
    with pytest.raises(ValidationError):
        to_constraints({**V5, "legs": [{**LEG, "city": "A", "nights": 2}], "open_slots": None})


def test_counted_days_are_one_night_fewer() -> None:
    c = TripConstraints(city="Tokyo", start_date=date(2031, 3, 4), nights=6)
    assert days_rule("6 days in Tokyo", c).nights == 5
    assert days_rule("6 days in Tokyo", c).legs[0].nights == 5
    assert days_rule("6 nights, so 7 days, in Tokyo", c).nights == 6  # nights said: as parsed
    assert days_rule("A week in Tokyo", c).nights == 6


def test_the_trip_card_settles_cities_dates_and_budget() -> None:
    card = {
        "country": "JP",
        "cities": [
            {"geonames_id": 1, "name": "Tokyo", "region": "Tokyo", "nights": 3},
            {"geonames_id": 2, "name": "Kyoto", "region": "Kyoto", "nights": None},
        ],
        "suggest_more": None,
        "start_date": "2031-03-04",
        "nights": 6,
        "travelers": 2,
        "budget_amount": 1000,
        "budget_currency": "USD",
        "budget_per": "person",
        "interests": ["Temples"],
    }
    parsed = to_constraints(
        {
            **V5,
            "legs": [{**LEG, "city": "Kyoto", "nights": 6, "must_include": ["Kinkaku-ji"]}],
            "open_slots": None,
            "nights": 6,
            "interests": ["temples", "ramen"],
        }
    )
    c = from_card(card, parsed)
    assert [(leg.city, leg.nights, leg.geonames_id) for leg in c.legs] == [
        ("Tokyo", 3, 1),
        ("Kyoto", None, 2),
    ]
    assert c.legs[1].must_include == ["Kinkaku-ji"]  # named in the notes, placed in its city
    assert c.budget_amount == Decimal(2000)  # per person, times two
    assert c.interests == ["Temples", "ramen"]
    assert from_card(card, None).legs[0].must_include == []  # notes unreadable: the card alone


def test_chosen_cities_join_in_the_shortest_order() -> None:
    points = {
        "Tokyo": CatalogPoint(1, "Tokyo", None, "JP", 35.69, 139.69),
        "Osaka": CatalogPoint(2, "Osaka", None, "JP", 34.69, 135.50),
        "Kyoto": CatalogPoint(3, "Kyoto", None, "JP", 35.02, 135.75),
    }
    c = to_constraints(
        {
            **V5,
            "legs": [{**LEG, "city": "Tokyo", "nights": 3}, {**LEG, "city": "Osaka", "nights": 3}],
            "nights": 8,
        }
    )
    chosen = [{"geonames_id": 3, "name": "Kyoto", "country": "JP", "nights": 2}]
    added = with_chosen(c, chosen, lambda name, country: points.get(name))
    assert [leg.city for leg in added.legs] == ["Tokyo", "Kyoto", "Osaka"]  # Kyoto on the way
    assert added.open_slots is None and added.leg_nights() == [3, 2, 3]
    too_many = [{"geonames_id": 3, "name": "Kyoto", "country": "JP", "nights": 5}]
    assert with_chosen(c, too_many, None).legs[2].nights is None  # shared out instead


def test_a_date_can_have_its_own_window() -> None:
    day = date(2031, 3, 7)
    museum = Candidate(
        place_id="m",
        name="Museum",
        location=Location(0, 0),
        visit_minutes=60,
        value=50,
        windows={day: (TimeWindow(9 * 60, 18 * 60),)},
    )
    plain = TripSpec(dates=(day,))
    arriving = TripSpec(dates=(day,), day_windows={day: (14 * 60, 22 * 60)})
    assert start_intervals(museum, day, plain) == [(9 * 60, 17 * 60)]
    assert start_intervals(museum, day, arriving) == [(14 * 60, 17 * 60)]
