"""The traveler's home currency from what the request says, in order of trust, and prices shown in
their own currency with the home equivalent beside them. No database."""

from datetime import date
from decimal import Decimal

import pytest

from backend.api.currency import detect_home_currency, money_view, reader_locale
from backend.rates import RateTable

RATES = RateTable(date(2031, 6, 1), {"USD": Decimal(1), "EUR": Decimal("0.92")})


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({"chosen": "JPY", "cookie": "EUR", "accept_language": "en-GB"}, ("JPY", "chosen")),
        ({"cookie": "eur", "accept_language": "en-GB"}, ("EUR", "cookie")),
        ({"cookie": "NOPE", "accept_language": "en-GB"}, ("GBP", "language_region")),
        # Their own settings outrank where the IP says they are: an American abroad keeps dollars.
        ({"accept_language": "en-US,en;q=0.9", "edge_country": "FR"}, ("USD", "language_region")),
        ({"accept_language": "fr", "edge_country": "CH"}, ("CHF", "edge")),
        ({"accept_language": "fr;q=0.8, de-AT"}, ("EUR", "language_region")),  # q order
        ({"accept_language": "ja"}, ("JPY", "language")),
        ({"accept_language": "es-419"}, ("EUR", "language")),  # a region that isn't a country
        ({}, (None, "none")),
        ({"accept_language": "*", "edge_country": "XX"}, (None, "none")),
    ],
)
def test_home_currency_comes_from_the_most_trusted_signal(
    kw: dict[str, str], expected: tuple[str | None, str]
) -> None:
    assert detect_home_currency(**kw) == expected


def test_amounts_are_formatted_for_the_readers_locale() -> None:
    assert reader_locale("de-DE,de;q=0.9") == "de-DE"
    assert reader_locale("xx-YY, fr;q=0.5") == "fr"
    assert reader_locale(None) == "en"


def test_a_price_shows_its_home_equivalent_when_the_currencies_differ() -> None:
    view = money_view(2400, "EUR", home="USD", rates=RATES, locale="en")
    assert view is not None and view.display == "€24.00"
    assert view.home is not None and view.home.amount_minor == 2609  # 24 / 0.92
    assert view.home.display == "≈ $26" and view.text == "€24.00 (≈ $26)"
    german = money_view(2400, "EUR", home="USD", rates=RATES, locale="de-DE")
    assert (
        german is not None and german.text == "24,00\N{NO-BREAK SPACE}€ (≈ 26\N{NO-BREAK SPACE}$)"
    )


def test_no_equivalent_without_a_different_home_or_rates() -> None:
    same = money_view(2400, "EUR", home="EUR", rates=RATES, locale="en")
    assert same is not None and same.home is None and same.text == "€24.00"
    unrated = money_view(2400, "EUR", home="BRL", rates=RATES, locale="en")
    assert unrated is not None and unrated.home is None
    assert money_view(2400, "EUR", home="USD", rates=None, locale="en").home is None  # type: ignore[union-attr]
    assert money_view(None, "EUR", home="USD", rates=RATES, locale="en") is None
