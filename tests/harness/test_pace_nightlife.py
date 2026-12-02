"""Pace, nights out, free time and rides (decision 13): read from the request and the card, asked
about once when missing, and turned into what the solvers need."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from backend.harness.constraints import (
    PARSE_SCHEMA,
    TripConstraints,
    going_out_days,
    to_constraints,
)
from backend.harness.legs import from_card
from backend.harness.orchestrator import (
    FREE_TIME_QUESTION_START,
    NIGHTLIFE_QUESTION_START,
    PREFERENCES_QUESTION_START,
    planning_question,
)
from backend.harness.tools import nights_out
from backend.transfers.rides import ride
from tests.harness.test_constraints import GOOD

START = date(2031, 3, 12)


def trip(**kw: object) -> TripConstraints:
    return TripConstraints(city="Riverton", start_date=START, nights=4, **kw)


def test_the_parse_reads_pace_free_time_nights_out_and_rides() -> None:
    c = to_constraints(
        {
            **GOOD,
            "pace": "relaxed",
            "free_blocks": [{"start": "15:00", "end": "18:00"}],
            "nightlife_nights": 2,
            "nightlife_until": "24:00",
            "rides": True,
        }
    )
    assert c.pace == "relaxed" and c.max_stops == 5
    assert [(b.start, b.end) for b in c.free_blocks] == [(time(15), time(18))]
    assert (c.nightlife_nights, c.nightlife_until, c.rides) == (2, time(23, 59), True)
    old = to_constraints(GOOD)  # a version 5 reply: the defaults
    assert (old.pace, old.max_stops, old.nightlife_nights, old.rides) == (None, 8, None, False)


def test_enums_in_the_parse_schema_are_plain_strings() -> None:
    # The provider rejects an enum whose declared type is a list ("Enum value 'relaxed' does not
    # match declared type"), so a nullable enum needs anyOf.
    def walk(node: object) -> None:
        if isinstance(node, dict):
            if "enum" in node:
                assert node.get("type") == "string", node
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(PARSE_SCHEMA)


def test_the_card_pace_and_rides_win_over_the_notes() -> None:
    card = {
        "country": "US",
        "cities": [{"name": "Riverton", "nights": 4, "geonames_id": 1}],
        "start_date": str(START),
        "nights": 4,
        "pace": "packed",
        "rides": True,
    }
    c = from_card(card, trip(pace="relaxed", nightlife_nights=1))
    assert (c.pace, c.rides, c.nightlife_nights) == ("packed", True, 1)


def test_nights_out_are_spread_and_end_on_the_last_night() -> None:
    assert going_out_days(4, 1) == [3]
    assert going_out_days(4, 2) == [1, 3]
    assert going_out_days(4, 9) == [0, 1, 2, 3]
    assert going_out_days(4, 0) == []


def test_nights_out_set_the_bars_and_run_the_day_late() -> None:
    c = trip(nightlife_nights=2, nightlife_until=time(23, 59))
    dates = tuple(START + timedelta(days=i) for i in range(4))
    bars, windows = nights_out(c, dates, {})
    assert dict(bars) == {dates[0]: 0, dates[1]: 3, dates[2]: 0, dates[3]: 3}  # 19:30 to midnight
    assert windows == {dates[1]: (time(9), time(23, 59)), dates[3]: (time(9), time(23, 59))}
    assert nights_out(trip(), dates, {}) == ((), {})  # not said: a couple of bars any evening


def test_each_planning_question_is_asked_once() -> None:
    q = planning_question(trip(interests=["nightlife"], pace="relaxed"), asked=())
    assert q is not None
    text_, options = q
    assert NIGHTLIFE_QUESTION_START in text_ and FREE_TIME_QUESTION_START in text_
    assert PREFERENCES_QUESTION_START not in text_  # they said what they like
    assert set(options) == {"nights", "until", "free"}
    assert planning_question(trip(interests=["nightlife"], pace="relaxed"), asked=[text_]) is None
    answered = trip(
        interests=["bars"],
        nightlife_nights=2,
        pace="relaxed",
        free_blocks=[{"start": time(13), "end": time(15)}],
    )
    assert planning_question(answered, asked=()) is None


def test_a_ride_is_priced_from_distance() -> None:
    r = ride(3.0)  # about 4 km by road
    assert 15 <= r.minutes <= 20
    assert r.price_usd == Decimal("10.59")


def test_the_summary_is_told_how_the_plan_gets_around() -> None:
    from backend.harness.orchestrator import TripOutcome, _getting_around_note, getting_around
    from backend.retrieval.candidates import LongLeg
    from backend.transfers.rides import Ride
    from backend.transfers.transit import TransitRoute

    day = date(2031, 3, 12)
    bus = TransitRoute(datetime(2031, 3, 12, 10), 25, "Bus 11", None, None, "NORTA")
    outcome = TripOutcome(request="r", constraints=trip(rides=True))
    outcome.names = {"a": "Audubon Park", "b": "City Park", "c": "Garden District"}
    outcome.long_legs = {
        (day, "a"): LongLeg("ride", Ride(20, Decimal("15"))),
        (day, "b"): LongLeg("transit", Ride(15, Decimal("9")), bus),
        (day, "c"): LongLeg("walk", Ride(12, Decimal("8"))),
    }
    g = getting_around(outcome)
    assert g == {
        "pays_for_rides_and_transit": True,
        "by_ride": ["Audubon Park"],
        "by_transit": [{"to": "City Park", "lines": "Bus 11"}],
        "long_walks_with_other_options": ["Garden District"],
    }
    note = _getting_around_note(g)
    assert "a taxi to Audubon Park" in note and "Bus 11 to City Park" in note
    assert _getting_around_note(getting_around(TripOutcome(request="r"))) == ""
