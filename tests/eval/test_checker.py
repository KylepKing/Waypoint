"""The checker, on an invented city. Phase 4's done-when: a deliberately broken plan is flagged on
each violation type, and a sound plan passes."""

import pytest

from backend.pipeline.parse_hours import ExceptionRow, TimeSpan
from eval.checker import Report, check
from eval.plan import Plan, PlannedHotel, TripRequest
from tests.eval.fake_city import (
    ALL_DAY,
    CITY,
    MON,
    TUE,
    FakeReference,
    facts,
    hours,
    plan,
    request,
    stop,
    t,
)

MUSEUM = facts("Harbour Museum", ALL_DAY, price=1500)
PARK = facts("Lantern Park", ALL_DAY, price=0)
CAFE = facts("Blue Door Cafe", hours("07:00", "15:00"), price=1200, category="restaurant")
BAR = facts("Night Owl Bar", hours("20:00", "02:00"), price=2000, category="venue")
INN = facts("Quayside Inn", price=10000, category="hotel")

REFERENCE = FakeReference(
    places=[MUSEUM, PARK, CAFE, BAR, INN],
    minutes={
        ("Harbour Museum", "Lantern Park"): 12,
        ("Lantern Park", "Blue Door Cafe"): 8,
        ("Harbour Museum", "Blue Door Cafe"): 15,
        ("Blue Door Cafe", "Night Owl Bar"): 20,
        ("Lantern Park", "Night Owl Bar"): 10,
        ("Harbour Museum", "Night Owl Bar"): 25,
        ("Quayside Inn", "Harbour Museum"): 5,
        ("Quayside Inn", "Lantern Park"): 9,
        ("Quayside Inn", "Blue Door Cafe"): 7,
        ("Quayside Inn", "Night Owl Bar"): 11,
    },
)

SOUND = plan(
    [
        stop("Blue Door Cafe", "09:00", "10:00"),
        stop("Lantern Park", "10:10", "11:30"),
        stop("Harbour Museum", "11:45", "14:00"),
    ],
    [stop("Harbour Museum", "10:00", "11:00"), stop("Night Owl Bar", "21:00", "23:00")],
    hotel=PlannedHotel(name="Quayside Inn"),
)


def run(p: Plan, req: TripRequest | None = None, ref: FakeReference = REFERENCE) -> Report:
    return check(p, req or request(), ref)


def test_a_sound_plan_passes_with_nothing_unverified() -> None:
    report = run(SOUND, request(budget=100_000))
    assert report.passed, report.violations
    assert report.unverified == ()
    assert report.counts() == {
        "hallucinated": 0,
        "hours": 0,
        "travel": 0,
        "budget": 0,
        "constraint": 0,
    }


# --- Phase 4 done-when: one deliberately broken plan per violation type ---------------------------

BROKEN = {
    "hallucinated": plan([stop("Museum of Imaginary Things", "10:00", "11:00")]),
    "hours": plan([stop("Blue Door Cafe", "15:30", "16:30")]),  # cafe closes at 15:00
    "travel": plan(  # 5 minutes for a 12-minute walk
        [stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:05", "12:00")]
    ),
    "budget": plan(
        [stop("Harbour Museum", "10:00", "11:00")], hotel=PlannedHotel(name="Quayside Inn")
    ),
}
BROKEN["constraint"] = plan([stop("Harbour Museum", "10:00", "11:00")])
BROKEN_REQUEST = {
    "budget": request(budget=5000),  # one night alone is $100
    "constraint": TripRequest(city=CITY, must_include=["Lantern Park"]),
}


@pytest.mark.parametrize("kind", list(BROKEN))
def test_each_violation_type_is_flagged(kind: str) -> None:
    report = run(BROKEN[kind], BROKEN_REQUEST.get(kind))
    assert not report.passed
    assert {v.kind for v in report.violations} == {kind}


# --- hallucinated places -------------------------------------------------------------------------


def test_names_match_despite_case_accents_and_word_order() -> None:
    p = plan([stop("the BLUE DOOR CAFÉ", "09:00", "10:00"), stop("Park Lantern", "10:10", "11:00")])
    assert run(p).count("hallucinated") == 0


def test_place_id_from_another_city_is_hallucinated() -> None:
    elsewhere = facts("Harbour Museum (Other City)")
    report = run(plan([stop("Harbour Museum", "10:00", "11:00", place_id=elsewhere.id)]))
    assert report.count("hallucinated") == 1


def test_unknown_hotel_is_hallucinated() -> None:
    p = plan([stop("Lantern Park", "10:00", "11:00")], hotel=PlannedHotel(name="Grand Imaginary"))
    assert run(p).count("hallucinated") == 1


def test_names_in_other_scripts() -> None:
    tower = facts("港の塔", ALL_DAY)
    ref = FakeReference(places=[tower])
    assert run(plan([stop("港の塔", "10:00", "11:00")]), ref=ref).passed
    assert run(plan([stop("山の寺", "10:00", "11:00")]), ref=ref).count("hallucinated") == 1


# --- hours ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arrival", "departure", "ok"),
    [
        ("07:00", "08:00", True),  # opens at 07:00
        ("06:30", "07:30", False),  # arrives before opening
        ("14:00", "15:00", True),  # leaves as it closes
        ("14:30", "15:30", False),  # still there after closing
    ],
)
def test_visit_must_start_and_end_inside_opening_hours(
    arrival: str, departure: str, ok: bool
) -> None:
    assert run(plan([stop("Blue Door Cafe", arrival, departure)])).passed is ok


def test_closed_weekday() -> None:
    weekdays_only = facts("Weekday Gallery", hours("10:00", "18:00", days=range(5)))
    ref = FakeReference(places=[weekdays_only])
    saturday = plan([stop("Weekday Gallery", "11:00", "12:00")], start=MON.replace(day=7))
    assert run(saturday, ref=ref).count("hours") == 1


def test_dated_closure_beats_the_weekly_hours() -> None:
    shut_monday = facts("Harbour Museum", ALL_DAY, exceptions=(ExceptionRow(MON, None),))
    ref = FakeReference(places=[shut_monday])
    assert run(plan([stop("Harbour Museum", "10:00", "11:00")]), ref=ref).count("hours") == 1
    tuesday = plan([stop("Harbour Museum", "10:00", "11:00")], start=TUE)
    assert run(tuesday, ref=ref).passed


def test_holiday_hours_replace_the_weekly_ones() -> None:
    short_day = ExceptionRow(MON, TimeSpan(t("10:00"), t("12:00"), False))
    ref = FakeReference(places=[facts("Harbour Museum", ALL_DAY, exceptions=(short_day,))])
    assert run(plan([stop("Harbour Museum", "13:00", "14:00")]), ref=ref).count("hours") == 1


def test_overnight_visit_inside_a_window_that_crosses_midnight() -> None:
    p = plan([stop("Night Owl Bar", "23:00", "01:30")])  # bar is open 20:00-02:00
    assert run(p).passed


def test_after_midnight_stop_is_checked_against_the_next_date() -> None:
    # The bar's Monday-night window covers Tuesday 00:00-02:00; a stop at 02:30 is after it.
    ok = plan([stop("Lantern Park", "21:00", "22:00"), stop("Night Owl Bar", "23:30", "01:00")])
    late = plan([stop("Lantern Park", "21:00", "22:00"), stop("Night Owl Bar", "02:30", "03:00")])
    assert run(ok).count("hours") == 0
    assert run(late).count("hours") == 1


def test_no_hours_on_record_is_unverified_not_a_violation() -> None:
    ref = FakeReference(places=[facts("Mystery Hall")])
    report = run(plan([stop("Mystery Hall", "03:00", "04:00")]), ref=ref)
    assert report.passed
    assert report.unverified == ("2031-06-02 Mystery Hall: no opening hours on record",)


def test_a_chain_passes_if_any_branch_is_open() -> None:
    early = facts("Daily Bakery", hours("06:00", "11:00"))
    late = facts("Daily Bakery ", hours("12:00", "20:00"))  # same name, other branch
    ref = FakeReference(places=[early, late])
    assert run(plan([stop("Daily Bakery", "13:00", "14:00")]), ref=ref).passed
    assert run(plan([stop("Daily Bakery", "11:15", "11:45")]), ref=ref).count("hours") == 1


# --- travel --------------------------------------------------------------------------------------


def test_gap_shorter_than_the_real_walk_is_flagged() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:05", "12:00")])
    (violation,) = run(p).violations
    assert violation.kind == "travel" and "real travel takes 12" in violation.detail


def test_one_minute_of_rounding_is_tolerated() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:11", "12:00")])
    assert run(p).passed


def test_overlapping_visits_are_a_travel_violation() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "10:30", "12:00")])
    assert run(p).count("travel") >= 1


def test_unknown_travel_time_is_unverified() -> None:
    ref = FakeReference(places=[MUSEUM, PARK])  # no minutes known
    p = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:01", "12:00")])
    report = run(p, ref=ref)
    assert report.passed
    assert "no travel time" in report.unverified[0]
    assert report.daily_travel_minutes == {MON: None}


def test_daily_travel_includes_the_hotel_legs() -> None:
    report = run(SOUND)
    # Monday: inn->cafe 7, cafe->park 8, park->museum 12, museum->inn 5
    assert report.daily_travel_minutes[MON] == 32
    assert report.daily_travel_minutes[TUE] == 5 + 25 + 11


def test_reference_is_asked_for_all_travel_times_up_front() -> None:
    ref = FakeReference(places=REFERENCE.places, minutes=REFERENCE.minutes)
    run(SOUND, ref=ref)
    assert set(ref.prefetched) == {CAFE.id, PARK.id, MUSEUM.id, BAR.id, INN.id}


# --- budget --------------------------------------------------------------------------------------


def test_cost_is_hotel_nights_plus_stops_times_travelers() -> None:
    report = run(SOUND, request(travelers=2))
    stops = 1200 + 0 + 1500 + 1500 + 2000
    assert report.cost_cents == 2 * 10000 + 2 * stops


def test_over_budget_by_the_cent() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00")])
    assert run(p, request(budget=1500)).passed
    assert run(p, request(budget=1499)).count("budget") == 1


def test_a_stated_cost_overrides_the_database_estimate() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00", cost_cents=500)])
    assert run(p, request(budget=600)).passed


def test_unknown_cost_is_unverified_unless_the_known_part_is_already_over() -> None:
    ref = FakeReference(places=[MUSEUM, facts("Pay What You Like", ALL_DAY, price=None)])
    p = plan(
        [stop("Harbour Museum", "10:00", "11:00"), stop("Pay What You Like", "12:00", "13:00")]
    )
    under = run(p, request(budget=10_000), ref=ref)
    assert under.passed and under.cost_cents is None
    assert "Pay What You Like" in under.unverified[-1]
    assert run(p, request(budget=1000), ref=ref).count("budget") == 1


def test_the_city_comes_from_the_request() -> None:
    elsewhere = TripRequest(city="somewhere-else")
    assert (
        run(plan([stop("Harbour Museum", "10:00", "11:00")]), elsewhere).count("hallucinated") == 1
    )
    assert CITY != "new-orleans"


# --- constraints: what was asked for -------------------------------------------------------------


def trip(**kw: object) -> TripRequest:
    return TripRequest(city=CITY, **kw)


def test_plan_days_must_match_the_trip_dates() -> None:
    two_days = plan(
        [stop("Lantern Park", "10:00", "11:00")], [stop("Lantern Park", "10:00", "11:00")]
    )
    assert run(two_days, trip(start_date=MON, nights=2)).passed
    (short,) = run(two_days, trip(start_date=MON, nights=3)).violations
    assert short.kind == "constraint" and "missing 2031-06-04" in short.detail
    (shifted,) = run(two_days, trip(start_date=TUE, nights=2)).violations
    assert (
        "missing 2031-06-04" in shifted.detail and "outside the trip 2031-06-02" in shifted.detail
    )


def test_stops_stay_inside_the_requested_day() -> None:
    p = plan([stop("Blue Door Cafe", "07:30", "08:30"), stop("Night Owl Bar", "21:00", "22:30")])
    report = run(p, trip(day_start=t("09:00"), day_end=t("22:00")))
    assert report.count("constraint") == 2
    assert run(p, trip(day_start=t("07:00"), day_end=t("23:00"))).passed


def test_must_include_and_must_avoid() -> None:
    p = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:15", "12:00")])
    assert run(p, trip(must_include=["lantern park"], must_avoid=["Night Owl Bar"])).passed
    report = run(p, trip(must_include=["Night Owl Bar"], must_avoid=["Harbour Museum"]))
    assert report.count("constraint") == 2
    assert {v.stop for v in report.violations} == {None, "Harbour Museum"}


def test_constraint_naming_an_unknown_place_is_unverified() -> None:
    report = run(SOUND, trip(must_include=["Castle of Nowhere"]))
    assert report.passed
    assert report.unverified == ("must-include 'Castle of Nowhere': no such place to look for",)
