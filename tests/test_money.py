"""Money in minor units with an ISO 4217 code: any country's currency, each currency's own decimal
places (not always two), and formatting in the reader's locale."""

from datetime import date
from decimal import Decimal

import pytest

from backend.money import (
    Money,
    UnknownCurrency,
    currency_for_country,
    format_minor,
    is_currency,
    minor_digits,
)


@pytest.mark.parametrize(
    ("country", "currency"),
    [("US", "USD"), ("FR", "EUR"), ("JP", "JPY"), ("KW", "KWD"), ("BR", "BRL"), ("gb", "GBP")],
)
def test_every_country_has_its_currency(country: str, currency: str) -> None:
    assert currency_for_country(country) == currency


def test_the_currency_depends_on_the_date() -> None:
    assert currency_for_country("HR", date(2020, 1, 1)) == "HRK"  # Croatia before the euro
    assert currency_for_country("HR", date(2024, 1, 1)) == "EUR"


def test_an_unknown_country_or_currency_is_refused() -> None:
    with pytest.raises(UnknownCurrency):
        currency_for_country("XX")
    with pytest.raises(UnknownCurrency):
        Money(100, "ZZZ")
    assert is_currency("EUR") and not is_currency("eur") and not is_currency("DOLLARS")


def test_minor_units_follow_the_currency() -> None:
    assert [minor_digits(c) for c in ("USD", "JPY", "KWD")] == [2, 0, 3]
    assert Money.of("12.5", "EUR") == Money(1250, "EUR")
    assert Money.of(1200, "JPY") == Money(1200, "JPY")
    assert Money.of("1.2345", "KWD") == Money(1235, "KWD")  # rounded half up, to fils
    assert Money(1235, "KWD").amount == Decimal("1.235")


def test_formatting_uses_the_readers_locale() -> None:
    assert Money(1250, "EUR").format("en") == "€12.50"
    assert Money(1250, "EUR").format("de-DE") == "12,50\N{NO-BREAK SPACE}€"
    assert Money(1200, "JPY").format() == "¥1,200"
    assert Money(1250, "EUR").format("not-a-locale") == "€12.50"
    assert str(Money(1250, "EUR")) == "12.50 EUR"
    assert format_minor(3000, "USD") == "$30.00" and format_minor(3000, None) == "3,000"
