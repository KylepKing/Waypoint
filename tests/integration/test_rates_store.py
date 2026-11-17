"""Stored exchange rates against a real database: fetched at most once a day, the stored table
used when the source fails (if it isn't too old), and nothing when there is nothing usable."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg

from backend.breaker import CircuitBreaker
from backend.rates import RatesUnavailable, RateTable, current_rates

NOW = datetime(2031, 6, 8, 12, 0, tzinfo=UTC)


class Source:
    def __init__(self, *tables: RateTable | Exception):
        self.queue = list(tables)
        self.calls = 0

    def __call__(self) -> RateTable:
        self.calls += 1
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def table(day: date, eur: str = "0.92") -> RateTable:
    return RateTable(day, {"USD": Decimal(1), "EUR": Decimal(eur)})


def rates(conn: psycopg.Connection[Any], source: Source, at: datetime = NOW, **kw: Any) -> Any:
    breaker = kw.pop("breaker", CircuitBreaker(3, 60))
    return current_rates(conn, source, breaker, now=lambda: at)


def age(conn: psycopg.Connection[Any], hours: float) -> None:
    conn.execute("UPDATE exchange_rates SET fetched_at = %s", (NOW - timedelta(hours=hours),))


def test_rates_are_fetched_once_and_then_read_from_the_database(
    conn: psycopg.Connection[Any],
) -> None:
    source = Source(table(date(2031, 6, 8)))
    first = rates(conn, source)
    again = rates(conn, source, NOW + timedelta(hours=3))
    assert first == again == table(date(2031, 6, 8)) and source.calls == 1


def test_rates_older_than_a_day_are_fetched_again(conn: psycopg.Connection[Any]) -> None:
    rates(conn, Source(table(date(2031, 6, 7))))
    age(conn, 25)
    source = Source(table(date(2031, 6, 8), "0.95"))
    assert rates(conn, source).per_usd["EUR"] == Decimal("0.95") and source.calls == 1


def test_a_failed_fetch_falls_back_to_recent_stored_rates(conn: psycopg.Connection[Any]) -> None:
    rates(conn, Source(table(date(2031, 6, 5))))
    age(conn, 72)
    assert rates(conn, Source(RatesUnavailable("429"))) == table(date(2031, 6, 5))


def test_stored_rates_too_old_to_trust_are_not_used(conn: psycopg.Connection[Any]) -> None:
    rates(conn, Source(table(date(2031, 5, 20))))  # 19 days before NOW: over FX_MAX_AGE_DAYS
    age(conn, 24 * 19)
    assert rates(conn, Source(RatesUnavailable("down"))) is None


def test_nothing_stored_and_the_source_down_means_no_rates(conn: psycopg.Connection[Any]) -> None:
    assert rates(conn, Source(RatesUnavailable("down"))) is None


def test_the_breaker_stops_asking_a_failing_source(conn: psycopg.Connection[Any]) -> None:
    breaker = CircuitBreaker(2, 600)
    source = Source(*[RatesUnavailable("down")] * 2)
    for _ in range(4):
        assert rates(conn, source, breaker=breaker) is None
    assert source.calls == 2
