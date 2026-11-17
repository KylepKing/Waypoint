"""Exchange rates: a free daily reference source, fetched at most once a day and kept in Postgres
(DECISIONS.md decision 9).

    current_rates(conn, fetch) -> RateTable | None
      the newest stored table if it is from the last FX_REFRESH_HOURS; else fetch, store, return it;
      if the fetch fails, the newest stored table up to FX_MAX_AGE_DAYS old; else None

Source: ExchangeRate-API's open endpoint (https://open.er-api.com/v6/latest/USD): no key, updated
once a day, about 160 currencies. Its terms (checked 2026-11-16) allow caching and commercial use;
they require the link "Rates By Exchange Rate API" (https://www.exchangerate-api.com) on pages that
show converted amounts, and forbid redistributing the data, so our API never exposes raw rates,
only amounts converted for a trip. The rates are for estimates, not transactions.

A table holds every currency's units per US dollar; any pair converts through it. The trip records
the table's date, so a plan can be checked against the rates it was made with.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import psycopg

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.money import Money, is_currency, minor_digits

logger = logging.getLogger(__name__)

SOURCE = "exchangerate-api"
ATTRIBUTION_URL = "https://www.exchangerate-api.com"


class RatesUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class RateTable:
    rate_date: date  # the day the source published these rates (UTC)
    per_usd: dict[str, Decimal]  # currency -> units of it per US dollar

    def can_convert(self, source: str, target: str) -> bool:
        return source == target or (source in self.per_usd and target in self.per_usd)

    def convert(self, money: Money, target: str) -> Money:
        """`money` in `target`, rounded half up to the target's minor unit."""
        if money.currency == target:
            return money
        if not self.can_convert(money.currency, target):
            raise RatesUnavailable(f"no rate between {money.currency} and {target}")
        major = money.amount / self.per_usd[money.currency] * self.per_usd[target]
        scale = Decimal(10) ** minor_digits(target)
        minor = (major * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return Money(int(minor), target)


Fetch = Callable[[], RateTable]


def fetch_open_er_api(client: httpx.Client | None = None) -> RateTable:
    """Today's table from the source. Raises RatesUnavailable on any failure."""
    settings = get_settings()
    http = client or httpx.Client(timeout=settings.fx_timeout_seconds)
    try:
        response = http.get(settings.fx_url)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RatesUnavailable(f"rate source failed: {type(exc).__name__}") from exc
    if body.get("result") != "success" or body.get("base_code") != "USD":
        raise RatesUnavailable(f"rate source said {body.get('result')!r}: {body.get('error-type')}")
    try:
        published = datetime.fromtimestamp(int(body["time_last_update_unix"]), UTC).date()
        rates = {
            code: Decimal(str(value))
            for code, value in body["rates"].items()
            if is_currency(code) and Decimal(str(value)) > 0
        }
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise RatesUnavailable(f"rate source sent an unexpected body: {exc}") from exc
    if "USD" not in rates:
        raise RatesUnavailable("rate source sent no USD rate")
    return RateTable(published, rates)


def current_rates(
    conn: psycopg.Connection[Any],
    fetch: Fetch,
    breaker: CircuitBreaker,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RateTable | None:
    """The rates to plan with, fetching at most once per FX_REFRESH_HOURS. None when there are no
    usable rates: the trip then plans without converting (and says so)."""
    settings = get_settings()
    stored = _newest(conn)
    if stored is not None and now() - stored[1] < timedelta(hours=settings.fx_refresh_hours):
        return stored[0]
    if breaker.allow():
        try:
            table = fetch()
        except RatesUnavailable as exc:
            logger.warning("exchange rates unavailable: %s", exc)
            breaker.failed()
        else:
            breaker.succeeded()
            _save(conn, table, now())
            return table
    if stored is not None and now().date() - stored[0].rate_date <= timedelta(
        days=settings.fx_max_age_days
    ):
        return stored[0]  # stale but recent enough: better than not converting
    return None


def _newest(conn: psycopg.Connection[Any]) -> tuple[RateTable, datetime] | None:
    row = conn.execute(
        "SELECT rate_date, max(fetched_at) FROM exchange_rates WHERE source = %s"
        " GROUP BY rate_date ORDER BY rate_date DESC LIMIT 1",
        (SOURCE,),
    ).fetchone()
    if row is None:
        return None
    rows = conn.execute(
        "SELECT currency, per_usd FROM exchange_rates WHERE source = %s AND rate_date = %s",
        (SOURCE, row[0]),
    ).fetchall()
    return RateTable(row[0], {c: Decimal(r) for c, r in rows}), row[1]


def _save(conn: psycopg.Connection[Any], table: RateTable, fetched_at: datetime) -> None:
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO exchange_rates (source, rate_date, currency, per_usd, fetched_at)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (source, rate_date, currency)"
            " DO UPDATE SET per_usd = EXCLUDED.per_usd, fetched_at = EXCLUDED.fetched_at",
            [(SOURCE, table.rate_date, c, r, fetched_at) for c, r in table.per_usd.items()],
        )
