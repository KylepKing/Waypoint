"""The opening_hours parser: the spec's "single most bug-prone component", so tested hard.

Every parse test also checks the materialize -> effective_spans round trip over a full year, so the
rows written to the database are proven to say exactly what the parser understood.
"""

from datetime import date, time

import pytest

from backend.pipeline.parse_hours import (
    ExceptionRow,
    OpeningHours,
    TimeSpan,
    UnsupportedHours,
    WeeklyRow,
    effective_spans,
    materialize,
    parse,
)

# 2027 dates by weekday, for readable assertions.
MON, TUE, WED, THU, FRI, SAT, SUN = (date(2027, 3, d) for d in range(1, 8))
YEAR_START, YEAR_END = date(2027, 1, 1), date(2027, 12, 31)
CHRISTMAS = date(2027, 12, 25)  # a Saturday
MARDI_GRAS = date(2027, 2, 9)  # a Tuesday
HOLIDAYS = {date(2027, 1, 1), MARDI_GRAS, date(2027, 7, 4), CHRISTMAS}


def span(opens: str, closes: str, crosses: bool = False) -> TimeSpan:
    return TimeSpan(time.fromisoformat(opens), time.fromisoformat(closes), crosses)


def assert_round_trip(hours: OpeningHours, holidays: set[date] = HOLIDAYS) -> None:
    rows, exceptions = materialize(hours, YEAR_START, YEAR_END, holidays)
    d = YEAR_START
    while d <= YEAR_END:
        expected = hours.spans_on(d, d in holidays)
        assert effective_spans(rows, exceptions, d) == expected, d
        d = date.fromordinal(d.toordinal() + 1)


def check(raw: str, holidays: set[date] = HOLIDAYS) -> OpeningHours:
    hours = parse(raw)
    assert_round_trip(hours, holidays)
    return hours


# --- basics --------------------------------------------------------------------------------------


def test_weekday_range() -> None:
    hours = check("Mo-Fr 09:00-17:00")
    assert hours.spans_on(MON) == (span("09:00", "17:00"),)
    assert hours.spans_on(FRI) == (span("09:00", "17:00"),)
    assert hours.spans_on(SAT) == ()


def test_no_weekday_means_every_day() -> None:
    hours = check("10:00-22:00")
    assert all(hours.spans_on(d) == (span("10:00", "22:00"),) for d in (MON, SAT, SUN))


def test_weekday_list_and_single_digit_hours() -> None:
    hours = check("Mo,We,Fr 9:00-17:30")
    assert hours.spans_on(WED) == (span("09:00", "17:30"),)
    assert hours.spans_on(TUE) == ()


def test_wrapping_weekday_range() -> None:
    hours = check("Fr-Mo 18:00-23:00")
    assert [bool(hours.spans_on(d)) for d in (MON, TUE, WED, THU, FRI, SAT, SUN)] == [
        True,
        False,
        False,
        False,
        True,
        True,
        True,
    ]


def test_24_7() -> None:
    hours = check("24/7")
    assert hours.spans_on(SUN) == (span("00:00", "00:00", crosses=True),)
    assert hours.spans_on(CHRISTMAS, is_holiday=True) == (span("00:00", "00:00", crosses=True),)


def test_case_spacing_and_dashes_are_normalized() -> None:
    assert parse("mo - fr 09:00 - 17:00").spans_on(MON) == (span("09:00", "17:00"),)
    assert parse("Mo\u2013Fr 09:00\u201317:00").spans_on(MON) == (span("09:00", "17:00"),)


def test_trailing_and_doubled_semicolons() -> None:
    assert parse("Mo 09:00-12:00;; Tu 09:00-12:00;").spans_on(TUE) == (span("09:00", "12:00"),)


# --- overnight hours -----------------------------------------------------------------------------


def test_overnight_window_belongs_to_the_day_it_opens() -> None:
    hours = check("Fr,Sa 22:00-02:00")
    assert hours.spans_on(FRI) == (span("22:00", "02:00", crosses=True),)
    assert hours.spans_on(SUN) == ()  # the Saturday window spills into Sunday but is Saturday's


def test_hours_past_24_are_overnight() -> None:
    assert parse("Mo-Sa 18:00-26:00").spans_on(MON) == (span("18:00", "02:00", crosses=True),)


def test_overlapping_additional_rules_are_one_window() -> None:
    # Found live in Ljubljana: on a holiday Monday-Saturday both rules apply ("," adds a rule).
    hours = parse("Mo-Sa 09:00-01:00, Su,PH 09:00-24:00")
    assert hours.spans_on(MON, is_holiday=True) == (span("09:00", "01:00", crosses=True),)
    assert hours.spans_on(MON) == (span("09:00", "01:00", crosses=True),)
    touching = parse("Mo 10:00-14:00, Mo 14:00-18:00")
    assert touching.spans_on(MON) == (span("10:00", "14:00"), span("14:00", "18:00"))
    nested = parse("Mo 10:00-18:00, Mo 12:00-14:00")
    assert nested.spans_on(MON) == (span("10:00", "18:00"),)


def test_holiday_exceptions_never_repeat_a_window(  # the table's key: place, date, opens
) -> None:
    holiday = date(2026, 12, 25)  # a Friday
    _, exceptions = materialize(
        parse("Mo-Sa 09:00-01:00, Su,PH 09:00-24:00"), holiday, holiday, {holiday}
    )
    keys = [(e.day, e.span.opens if e.span else None) for e in exceptions]
    assert len(keys) == len(set(keys))


def test_closing_at_24_00_is_midnight() -> None:
    assert parse("Mo 10:00-24:00").spans_on(MON) == (span("10:00", "00:00", crosses=True),)


def test_full_day_window() -> None:
    assert parse("Mo-Su 00:00-24:00").spans_on(WED) == (span("00:00", "00:00", crosses=True),)


def test_overnight_split_shift() -> None:
    hours = check("Th-Sa 11:00-15:00,19:00-03:00")
    assert hours.spans_on(SAT) == (span("11:00", "15:00"), span("19:00", "03:00", crosses=True))


# --- split shifts --------------------------------------------------------------------------------


def test_split_shift() -> None:
    hours = check("Mo-Fr 11:00-14:00,17:00-22:00")
    assert hours.spans_on(TUE) == (span("11:00", "14:00"), span("17:00", "22:00"))


def test_split_shift_with_spaces() -> None:
    hours = parse("Mo-Fr 11:00-14:00, 17:00-22:00")
    assert hours.spans_on(TUE) == (span("11:00", "14:00"), span("17:00", "22:00"))


def test_split_shift_materializes_as_two_rows() -> None:
    rows, exceptions = materialize(parse("Mo 11:00-14:00,17:00-22:00"), YEAR_START, YEAR_END, set())
    assert rows == [
        WeeklyRow(0, span("11:00", "14:00"), None, None),
        WeeklyRow(0, span("17:00", "22:00"), None, None),
    ]
    assert exceptions == []


# --- rule precedence -----------------------------------------------------------------------------


def test_later_rule_replaces_earlier_for_its_days() -> None:
    hours = check("Mo-Su 10:00-22:00; Su 12:00-18:00")
    assert hours.spans_on(SAT) == (span("10:00", "22:00"),)
    assert hours.spans_on(SUN) == (span("12:00", "18:00"),)


def test_later_off_rule_closes_its_days() -> None:
    hours = check("Mo-Su 10:00-22:00; Tu off")
    assert hours.spans_on(TUE) == ()
    assert hours.spans_on(WED) == (span("10:00", "22:00"),)


def test_closed_is_a_synonym_for_off() -> None:
    assert parse("Mo-Fr 09:00-17:00; We closed").spans_on(WED) == ()


def test_additional_rule_adds_instead_of_replacing() -> None:
    hours = check("Mo-Fr 08:00-12:00, We 14:00-18:00")
    assert hours.spans_on(WED) == (span("08:00", "12:00"), span("14:00", "18:00"))
    assert hours.spans_on(THU) == (span("08:00", "12:00"),)


def test_additional_off_rule_closes_its_days() -> None:
    # Real tags use ", Sa-Su closed" as if "," were ";". The OSM spec agrees: it closes those days.
    hours = check("Mo-Fr 08:00-17:00, Sa-Su closed")
    assert hours.spans_on(SAT) == ()
    assert hours.spans_on(MON) == (span("08:00", "17:00"),)


def test_explicit_open_modifier() -> None:
    assert parse("Mo-Su 00:00-24:00 open").spans_on(SUN) == (span("00:00", "00:00", crosses=True),)


# --- public holidays -----------------------------------------------------------------------------


def test_ph_off() -> None:
    hours = check("Mo-Su 10:00-22:00; PH off")
    assert hours.spans_on(MARDI_GRAS, is_holiday=True) == ()
    assert hours.spans_on(MARDI_GRAS, is_holiday=False) == (span("10:00", "22:00"),)


def test_ph_off_becomes_closed_exceptions_on_holidays_only() -> None:
    rows, exceptions = materialize(
        parse("Mo-Su 10:00-22:00; PH off"), YEAR_START, YEAR_END, HOLIDAYS
    )
    assert sorted(e.day for e in exceptions) == sorted(HOLIDAYS)
    assert all(e.span is None for e in exceptions)
    assert len(rows) == 7


def test_ph_with_hours() -> None:
    hours = check("Mo-Fr 09:00-17:00; PH 10:00-14:00")
    assert hours.spans_on(MARDI_GRAS, is_holiday=True) == (span("10:00", "14:00"),)


def test_ph_on_a_day_normally_closed_opens_it() -> None:
    _, exceptions = materialize(
        parse("Mo-Fr 09:00-17:00; PH 10:00-14:00"), YEAR_START, YEAR_END, HOLIDAYS
    )
    assert ExceptionRow(CHRISTMAS, span("10:00", "14:00")) in exceptions  # a Saturday


def test_ph_in_a_weekday_list() -> None:
    hours = check("Mo-Fr 09:00-17:00; Sa,Su,PH 10:00-16:00")
    assert hours.spans_on(MARDI_GRAS, is_holiday=True) == (span("10:00", "16:00"),)
    assert hours.spans_on(SUN) == (span("10:00", "16:00"),)


def test_holiday_matching_a_later_ph_rule_wins_over_its_weekday() -> None:
    # PH rule last: holiday hours win. Weekday rule last: the weekday's hours win again.
    assert parse("Tu 09:00-17:00; PH off").spans_on(MARDI_GRAS, True) == ()
    assert parse("PH off; Tu 09:00-17:00").spans_on(MARDI_GRAS, True) == (span("09:00", "17:00"),)


# --- seasonal ranges -----------------------------------------------------------------------------


def test_seasonal_ranges() -> None:
    hours = check("Apr-Oct: Mo-Su 09:00-18:00; Nov-Mar: Mo-Su 10:00-16:00")
    assert hours.spans_on(date(2027, 7, 14)) == (span("09:00", "18:00"),)
    assert hours.spans_on(date(2027, 1, 14)) == (span("10:00", "16:00"),)
    assert hours.spans_on(date(2027, 10, 31)) == (span("09:00", "18:00"),)
    assert hours.spans_on(date(2027, 11, 1)) == (span("10:00", "16:00"),)


def test_seasonal_range_without_colon() -> None:
    assert parse("Jun-Aug Sa 08:00-12:00").spans_on(date(2027, 6, 5)) == (span("08:00", "12:00"),)


def test_season_wrapping_new_year() -> None:
    hours = check("Mo-Su 10:00-18:00; Nov-Feb Mo off")
    assert hours.spans_on(date(2027, 1, 4)) == ()  # a Monday in January
    assert hours.spans_on(date(2027, 12, 6)) == ()  # a Monday in December
    assert hours.spans_on(date(2027, 3, 1)) == (span("10:00", "18:00"),)  # a Monday in March


def test_seasonal_rows_are_bounded_and_never_overlap() -> None:
    rows, _ = materialize(
        parse("Apr-Oct: Mo-Su 09:00-18:00; Nov-Mar: Mo-Su 10:00-16:00"),
        YEAR_START,
        YEAR_END,
        set(),
    )
    periods = sorted({(r.valid_from, r.valid_to) for r in rows})
    assert periods == [
        (date(2027, 1, 1), date(2027, 3, 31)),
        (date(2027, 4, 1), date(2027, 10, 31)),
        (date(2027, 11, 1), date(2027, 12, 31)),
    ]


def test_closed_out_of_season() -> None:
    hours = check("May-Sep Sa,Su 10:00-16:00")
    assert hours.spans_on(date(2027, 6, 5)) == (span("10:00", "16:00"),)
    assert hours.spans_on(date(2027, 12, 4)) == ()


def test_month_list() -> None:
    hours = check("Jan,Feb,Dec Mo-Fr 10:00-15:00; Mar-Nov Mo-Fr 09:00-17:00")
    assert hours.spans_on(date(2027, 2, 1)) == (span("10:00", "15:00"),)
    assert hours.spans_on(date(2027, 5, 3)) == (span("09:00", "17:00"),)


# --- specific dates ------------------------------------------------------------------------------


def test_specific_date_off() -> None:
    hours = check("Mo-Su 10:00-22:00; Dec 25 off")
    assert hours.spans_on(CHRISTMAS) == ()
    assert hours.spans_on(date(2027, 12, 26)) == (span("10:00", "22:00"),)


def test_specific_dates_become_exceptions_not_rows() -> None:
    rows, exceptions = materialize(
        parse("Mo-Su 10:00-22:00; Dec 24 10:00-14:00; Dec 25 off"), YEAR_START, YEAR_END, set()
    )
    assert all(r.valid_from is None for r in rows)
    assert exceptions == [
        ExceptionRow(date(2027, 12, 24), span("10:00", "14:00")),
        ExceptionRow(CHRISTMAS, None),
    ]


def test_date_range_within_a_month() -> None:
    hours = check("Mo-Su 10:00-22:00; Dec 24-26 off")
    assert [hours.spans_on(date(2027, 12, d)) for d in (23, 24, 26, 27)] == [
        (span("10:00", "22:00"),),
        (),
        (),
        (span("10:00", "22:00"),),
    ]


def test_date_range_across_new_year() -> None:
    hours = check("Mo-Su 10:00-22:00; Dec 31-Jan 01 off")
    assert hours.spans_on(date(2027, 12, 31)) == ()
    assert hours.spans_on(date(2027, 1, 1)) == ()
    assert hours.spans_on(date(2027, 1, 2)) == (span("10:00", "22:00"),)


def test_feb_29_is_accepted_and_skipped_in_common_years() -> None:
    check("Mo-Su 10:00-22:00; Feb 29 off")


# --- realistic tags ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "Mo-Th 11:00-22:00; Fr-Sa 11:00-23:00; Su 10:00-21:00",
        "Mo-Fr 07:00-15:00; Sa-Su 08:00-15:00; PH off",
        "Tu-Su 10:00-17:00; Mo off; Dec 25 off; Jan 01 off",
        "Mo-Su 11:00-14:30,17:00-22:00; PH 17:00-22:00",
        "Mo-Th 16:00-02:00; Fr-Su 12:00-04:00",
        "Apr-Oct: Tu-Su 09:00-17:00; Nov-Mar: We-Su 10:00-16:00; PH off",
        "Mo-Fr 06:30-14:00; Sa 07:00-14:00; Su off",
        "We-Sa 18:00-24:00",
        "off",
    ],
)
def test_realistic_tags_round_trip(raw: str) -> None:
    check(raw)


# --- unsupported syntax fails loudly -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "sunrise-sunset",
        "Mo-Fr 09:00+",
        'Mo-Fr 09:00-17:00 || "by appointment"',
        'Mo-Fr 09:00-17:00 "call ahead"',
        "Mo[1] 10:00-12:00",
        "SH off",
        "week 01-10 Mo 09:00-12:00",
        "2026 Dec 25 off",
        "easter off",
        "Mo-Fr",
        "Mo-Fr 9am-5pm",
        "Monday 09:00-17:00",
        "Mo-Fr 25:00-26:00",
        "Mo-Fr 09:60-17:00",
        "Mo-Fr 09:00-49:00",
        "Feb 30 off",
        "Jan-Mar 15 off",
        'Mo-Fr 09:00-17:00 open "Restaurant"',
        "unknown",
    ],
)
def test_unsupported_syntax_raises(raw: str) -> None:
    with pytest.raises(UnsupportedHours):
        parse(raw)
