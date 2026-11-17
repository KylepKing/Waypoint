"""Exchange rates: converting any pair through the dollar at each currency's own precision, and
reading the daily source, with a fake HTTP server. No network."""

from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from backend.money import Money
from backend.rates import RatesUnavailable, RateTable, fetch_open_er_api

TABLE = RateTable(
    date(2031, 6, 1),
    {"USD": Decimal(1), "EUR": Decimal("0.92"), "JPY": Decimal("150.5"), "KWD": Decimal("0.307")},
)


def test_any_pair_converts_through_the_dollar() -> None:
    assert TABLE.convert(Money(10_000, "USD"), "EUR") == Money(9200, "EUR")
    assert TABLE.convert(Money(9200, "EUR"), "JPY") == Money(15050, "JPY")  # no minor unit
    assert TABLE.convert(Money(1000, "EUR"), "KWD") == Money(3337, "KWD")  # 3.336956... rounded
    assert TABLE.convert(Money(500, "EUR"), "EUR") == Money(500, "EUR")


def test_a_currency_without_a_rate_cant_convert() -> None:
    assert TABLE.can_convert("EUR", "EUR") and not TABLE.can_convert("EUR", "BRL")
    with pytest.raises(RatesUnavailable):
        TABLE.convert(Money(100, "BRL"), "EUR")


def source(status: int = 200, /, **body: Any) -> httpx.Client:
    payload = {
        "result": "success",
        "base_code": "USD",
        "time_last_update_unix": 1938643200,  # 2031-06-08 00:00 UTC
        "rates": {"USD": 1, "EUR": 0.92, "JPY": 150.5, "XYZ": 3, "BAD": 0},
        **body,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://open.er-api.com/v6/latest/USD"
        return httpx.Response(status, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_daily_table_is_read_with_its_publication_date() -> None:
    table = fetch_open_er_api(source())
    assert table.rate_date == date(2031, 6, 8)
    # Codes that aren't ISO 4217, and non-positive rates, are dropped.
    assert table.per_usd == {"USD": 1, "EUR": Decimal("0.92"), "JPY": Decimal("150.5")}


@pytest.mark.parametrize(
    "client",
    [
        source(429),  # rate limited
        source(500),
        source(result="error", **{"error-type": "unsupported-code"}),
        source(base_code="EUR"),
        source(rates={"EUR": 0.9}),  # no dollar
        source(time_last_update_unix="soon"),
    ],
)
def test_a_failing_or_odd_source_is_unavailable(client: httpx.Client) -> None:
    with pytest.raises(RatesUnavailable):
        fetch_open_er_api(client)
