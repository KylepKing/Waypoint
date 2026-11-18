"""OSM `opening_hours` strings -> weekly windows plus dated exceptions.

The full opening_hours grammar is large. This parser covers the subset that real tags overwhelmingly
use, and raises `UnsupportedHours` on anything else, so a place ends up with *no* hours rather than
*wrong* hours. A place with no hours is never scheduled.

Supported:
    24/7
    rules separated by ";"                    Mo-Fr 09:00-17:00; Sa 10:00-14:00
    additional rules after ","                Mo-Fr 08:00-12:00, We 14:00-18:00
                                              Mo-Fr 08:00-17:00, Sa,Su off
    month and date selectors, optional ":"    Apr-Oct: ...   Jan,Feb ...   Dec 25 off
                                              Dec 24-26 ...  Dec 24-Jan 02 ...
    weekday selectors, wrapping, lists        Mo  Mo-Fr  Fr-Mo  Mo,We,Fr  Sa,Su,PH
    public holidays                           PH off   PH 10:00-14:00
    split shifts                              11:00-14:00,17:00-22:00
    past midnight                             22:00-02:00   22:00-26:00   10:00-24:00
    closed, and an explicit "open"            off   closed   Mo-Su 00:00-24:00 open

Semantics follow the OSM spec: rules apply in order, and a later rule that matches a date replaces
the earlier rule's hours for that date, unless it is an additional rule, which adds to them (an
additional "off" rule still closes its days, which is how ", Sa-Su closed" is meant). A
window belongs to the day it opens on: "Fr 22:00-02:00" is a Friday window that closes on Saturday.

`materialize` turns parsed hours into the rows the database stores, and `effective_spans` is the
reverse: the hours for one date, read from those rows. The tests check the two agree on every date.
"""

import re
from collections.abc import Container, Iterable, Iterator
from dataclasses import dataclass
from datetime import date, time, timedelta
from itertools import groupby

WEEKDAYS = ("mo", "tu", "we", "th", "fr", "sa", "su")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

_MONTH = r"(?:" + "|".join(MONTHS) + r")"
_WEEKDAY = r"(?:" + "|".join(WEEKDAYS) + r")"

# One month/date selector item: Jan | Jan-Mar | Dec 25 | Dec 24-26 | Dec 24-Jan 02
_DATE_ITEM = re.compile(
    rf"(?P<m1>{_MONTH})(?:\s+(?P<d1>\d{{1,2}}))?"
    rf"(?:\s*-\s*(?:(?P<m2>{_MONTH})(?:\s+(?P<d2>\d{{1,2}}))?|(?P<d2_same>\d{{1,2}})))?"
)
_WEEKDAY_ITEM = re.compile(rf"(?P<w1>{_WEEKDAY})(?:\s*-\s*(?P<w2>{_WEEKDAY}))?|(?P<ph>ph)")
_TIME_ITEM = re.compile(r"(?P<h1>\d{1,2}):(?P<m1>\d{2})\s*-\s*(?P<h2>\d{1,2}):(?P<m2>\d{2})")
_OFF = re.compile(r"(?:off|closed)\b")
_OPEN = re.compile(r"open\b")


class UnsupportedHours(ValueError):
    """The string is malformed, or uses opening_hours syntax this parser deliberately skips."""


@dataclass(frozen=True, order=True)
class TimeSpan:
    opens: time
    closes: time  # a clock time on the next day when crosses_midnight
    crosses_midnight: bool


@dataclass(frozen=True)
class DateRange:
    """Inclusive (month, day) bounds, ignoring the year. Wraps over New Year when start > end."""

    start: tuple[int, int]
    end: tuple[int, int]
    specific: bool  # names a day ("Dec 25"), rather than whole months ("Apr-Oct")

    def contains(self, d: date) -> bool:
        key = (d.month, d.day)
        if self.start <= self.end:
            return self.start <= key <= self.end
        return key >= self.start or key <= self.end


@dataclass(frozen=True)
class Rule:
    dates: tuple[DateRange, ...]  # empty: all year
    weekdays: frozenset[int] | None  # None: no weekday selector
    holidays: bool  # PH appears in the weekday selector
    spans: tuple[TimeSpan, ...]  # empty: closed
    additional: bool = False

    def matches(self, d: date, is_holiday: bool) -> bool:
        if self.dates and not any(r.contains(d) for r in self.dates):
            return False
        if self.weekdays is None and not self.holidays:
            return True
        return (self.weekdays is not None and d.weekday() in self.weekdays) or (
            self.holidays and is_holiday
        )


@dataclass(frozen=True)
class OpeningHours:
    rules: tuple[Rule, ...]

    def spans_on(self, d: date, is_holiday: bool = False) -> tuple[TimeSpan, ...]:
        """The windows opening on date `d`. Empty means closed."""
        spans: tuple[TimeSpan, ...] = ()
        for rule in self.rules:
            if rule.matches(d, is_holiday):
                spans = spans + rule.spans if rule.additional and rule.spans else rule.spans
        return _merged(spans)


# --- parsing -------------------------------------------------------------------------------------


def parse(raw: str) -> OpeningHours:
    """Parse an OSM opening_hours value. Raises UnsupportedHours."""
    text = raw.strip().lower().replace("\u2013", "-").replace("\u2014", "-")
    if not text:
        raise UnsupportedHours("empty value")
    if "||" in text or '"' in text:
        raise UnsupportedHours("fallback rules and comments are not supported")
    rules: list[Rule] = []
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if chunk:
            rules.extend(_parse_rule_sequence(chunk))
    if not rules:
        raise UnsupportedHours("no rules")
    return OpeningHours(tuple(rules))


def _parse_rule_sequence(text: str) -> Iterator[Rule]:
    """One ";"-separated chunk: a rule, possibly followed by ", "-joined additional rules."""
    pos = 0
    additional = False
    while True:
        rule, pos = _parse_rule(text, pos, additional)
        yield rule
        pos = _skip_space(text, pos)
        if pos == len(text):
            return
        if text[pos] != ",":
            raise UnsupportedHours(f"unexpected {text[pos:]!r}")
        pos += 1
        additional = True


def _parse_rule(text: str, pos: int, additional: bool) -> tuple[Rule, int]:
    if text.startswith("24/7", pos):
        return Rule((), None, False, (TimeSpan(time(0), time(0), True),), additional), pos + 4

    dates, pos = _parse_dates(text, pos)
    if dates:
        pos = _skip_space(text, pos)
        if pos < len(text) and text[pos] == ":":
            pos += 1
    weekdays, holidays, pos = _parse_weekdays(text, _skip_space(text, pos))
    pos = _skip_space(text, pos)

    if (m := _OFF.match(text, pos)) is not None:
        return Rule(dates, weekdays, holidays, (), additional), m.end()

    spans, pos = _parse_times(text, pos)
    if not spans:
        raise UnsupportedHours(f"expected times or 'off' at {text[pos:]!r}")
    if (m := _OPEN.match(text, _skip_space(text, pos))) is not None:
        pos = m.end()
    return Rule(dates, weekdays, holidays, spans, additional), pos


def _parse_dates(text: str, pos: int) -> tuple[tuple[DateRange, ...], int]:
    ranges: list[DateRange] = []
    while (m := _DATE_ITEM.match(text, pos)) is not None:
        ranges.append(_date_range(m))
        pos = m.end()
        nxt = _skip_space(text, pos)
        if (
            nxt < len(text)
            and text[nxt] == ","
            and _DATE_ITEM.match(text, _skip_space(text, nxt + 1))
        ):
            pos = _skip_space(text, nxt + 1)
        else:
            break
    if ranges and len({r.specific for r in ranges}) > 1:
        raise UnsupportedHours("mixing whole months and specific dates in one selector")
    return tuple(ranges), pos


def _date_range(m: re.Match[str]) -> DateRange:
    m1 = MONTHS.index(m["m1"]) + 1
    m2: int
    d1 = int(m["d1"]) if m["d1"] else None
    d2: int | None
    if m["d2_same"]:
        if d1 is None:
            raise UnsupportedHours(f"ambiguous date range {m[0]!r}")
        m2, d2 = m1, int(m["d2_same"])
    elif m["m2"]:
        m2, d2 = MONTHS.index(m["m2"]) + 1, int(m["d2"]) if m["d2"] else None
    else:
        m2, d2 = m1, d1
    if (d1 is None) != (d2 is None):
        raise UnsupportedHours(f"mixed month and day bounds in {m[0]!r}")
    for month, day in ((m1, d1), (m2, d2)):
        if day is not None and not 1 <= day <= _days_in_month(month):
            raise UnsupportedHours(f"no day {day} in month {month}")
    if d1 is None or d2 is None:
        return DateRange((m1, 1), (m2, _days_in_month(m2)), specific=False)
    return DateRange((m1, d1), (m2, d2), specific=True)


def _parse_weekdays(text: str, pos: int) -> tuple[frozenset[int] | None, bool, int]:
    days: set[int] = set()
    holidays = False
    matched = False
    while (m := _WEEKDAY_ITEM.match(text, pos)) is not None:
        matched = True
        if m["ph"]:
            holidays = True
        else:
            days.update(_weekday_range(WEEKDAYS.index(m["w1"]), m["w2"]))
        pos = m.end()
        if pos < len(text) and text[pos] == "[":
            raise UnsupportedHours("nth-weekday selectors are not supported")
        nxt = _skip_space(text, pos)
        if (
            nxt < len(text)
            and text[nxt] == ","
            and _WEEKDAY_ITEM.match(text, _skip_space(text, nxt + 1))
        ):
            pos = _skip_space(text, nxt + 1)
        else:
            break
    if re.match(r"sh\b|week\b|\d{4}\b|easter\b", text[pos:]):
        raise UnsupportedHours(f"unsupported selector at {text[pos:]!r}")
    if not matched:
        return None, False, pos
    return (frozenset(days) if days else None), holidays, pos


def _weekday_range(start: int, end_name: str | None) -> Iterator[int]:
    end = start if end_name is None else WEEKDAYS.index(end_name)
    day = start
    while True:
        yield day
        if day == end:
            return
        day = (day + 1) % 7


def _parse_times(text: str, pos: int) -> tuple[tuple[TimeSpan, ...], int]:
    spans: list[TimeSpan] = []
    while (m := _TIME_ITEM.match(text, pos)) is not None:
        spans.append(_time_span(m))
        pos = m.end()
        if pos < len(text) and text[pos] in "+(":
            raise UnsupportedHours("open-ended and variable times are not supported")
        nxt = _skip_space(text, pos)
        if (
            nxt < len(text)
            and text[nxt] == ","
            and _TIME_ITEM.match(text, _skip_space(text, nxt + 1))
        ):
            pos = _skip_space(text, nxt + 1)
        else:
            break
    return tuple(spans), pos


def _time_span(m: re.Match[str]) -> TimeSpan:
    h1, m1, h2, m2 = (int(m[g]) for g in ("h1", "m1", "h2", "m2"))
    if m1 > 59 or m2 > 59 or h1 > 23 or h2 > 48 or (h2 == 48 and m2 > 0):
        raise UnsupportedHours(f"invalid time in {m[0]!r}")
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if end <= start:  # 22:00-02:00, or 00:00-00:00 for a full day
        end += 24 * 60
    if end - start > 24 * 60:
        raise UnsupportedHours(f"window longer than a day in {m[0]!r}")
    crosses = end >= 24 * 60
    closes = end - 24 * 60 if crosses else end
    return TimeSpan(time(h1, m1), time(closes // 60, closes % 60), crosses)


def _merged(spans: Iterable[TimeSpan]) -> tuple[TimeSpan, ...]:
    """The windows, sorted, with overlapping ones joined. Additional rules can overlap: with
    "Mo-Sa 09:00-01:00, Su,PH 09:00-24:00" a holiday Friday has both, which is one window
    09:00-01:00 (and two rows opening at 09:00 would break the exceptions table's key). Windows
    that only touch (10:00-14:00, 14:00-18:00) stay as written. None grows past a day."""
    joined: list[list[int]] = []
    for start, end in sorted({_minutes(s) for s in spans}):
        if joined and start < joined[-1][1]:
            joined[-1][1] = min(max(joined[-1][1], end), joined[-1][0] + 24 * 60)
        else:
            joined.append([start, end])
    return tuple(_span_of(start, end) for start, end in joined)


def _minutes(s: TimeSpan) -> tuple[int, int]:
    start = s.opens.hour * 60 + s.opens.minute
    end = s.closes.hour * 60 + s.closes.minute + (24 * 60 if s.crosses_midnight else 0)
    return start, end


def _span_of(start: int, end: int) -> TimeSpan:
    crosses = end >= 24 * 60
    closes = end - 24 * 60 if crosses else end
    return TimeSpan(time(start // 60, start % 60), time(closes // 60, closes % 60), crosses)


def _skip_space(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] == " ":
        pos += 1
    return pos


def _days_in_month(month: int) -> int:
    return 29 if month == 2 else 30 if month in (4, 6, 9, 11) else 31


# --- materializing to rows -----------------------------------------------------------------------


@dataclass(frozen=True)
class WeeklyRow:
    weekday: int  # 0 = Monday
    span: TimeSpan
    valid_from: date | None
    valid_to: date | None


@dataclass(frozen=True)
class ExceptionRow:
    day: date
    span: TimeSpan | None  # None: closed all day


def materialize(
    hours: OpeningHours, start: date, end: date, holidays: Container[date]
) -> tuple[list[WeeklyRow], list[ExceptionRow]]:
    """Rows for the opening_hours and opening_hours_exceptions tables, covering start..end.

    Seasonal rules ("Apr-Oct ...") split the range into periods, each with its own weekly rows
    bounded by valid_from/valid_to, so no date ever falls under two sets of rows. Without seasonal
    rules there is one period and its rows have no bounds. Whatever the weekly rows get wrong for a
    particular date (holidays, "Dec 25 off") becomes an exception row for that date.
    """
    seasonal = [i for i, r in enumerate(hours.rules) if r.dates and not r.dates[0].specific]
    weekly_rules = OpeningHours(
        tuple(r for r in hours.rules if not (r.dates and r.dates[0].specific))
    )

    def season(d: date) -> frozenset[int]:
        return frozenset(i for i in seasonal if any(dr.contains(d) for dr in hours.rules[i].dates))

    rows: list[WeeklyRow] = []
    exceptions: list[ExceptionRow] = []
    periods = [list(days) for _, days in groupby(_dates(start, end), key=season)]
    bounded = len(periods) > 1 or bool(seasonal)

    for days in periods:
        valid_from, valid_to = (days[0], days[-1]) if bounded else (None, None)
        norm: dict[int, tuple[TimeSpan, ...]] = {}
        for d in days[:7]:
            norm[d.weekday()] = weekly_rules.spans_on(d)
            rows.extend(WeeklyRow(d.weekday(), s, valid_from, valid_to) for s in norm[d.weekday()])
        for d in days:
            actual = hours.spans_on(d, d in holidays)
            if actual != norm[d.weekday()]:
                if actual:
                    exceptions.extend(ExceptionRow(d, s) for s in actual)
                else:
                    exceptions.append(ExceptionRow(d, None))

    return sorted(rows, key=_row_key), exceptions


def effective_spans(
    rows: Iterable[WeeklyRow], exceptions: Iterable[ExceptionRow], d: date
) -> tuple[TimeSpan, ...]:
    """The windows opening on `d`, read back from stored rows: exceptions, else weekly rows."""
    todays = [e for e in exceptions if e.day == d]
    if todays:
        return tuple(sorted(e.span for e in todays if e.span is not None))
    return tuple(
        sorted(
            r.span
            for r in rows
            if r.weekday == d.weekday()
            and (r.valid_from is None or r.valid_from <= d)
            and (r.valid_to is None or d <= r.valid_to)
        )
    )


def _dates(start: date, end: date) -> Iterator[date]:
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def _row_key(row: WeeklyRow) -> tuple[date, int, TimeSpan]:
    return (row.valid_from or date.min, row.weekday, row.span)
