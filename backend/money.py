"""Money: an amount in minor units plus an ISO 4217 code (DECISIONS.md decision 9).

Not every currency has cents: the yen has no minor unit, the Kuwaiti dinar has three decimal
places. So an amount is stored as an integer count of the currency's smallest unit, with the code
next to it, and the number of decimal places comes from the currency, never assumed to be two.

Which currency a country uses, and each currency's decimal places, come from the Unicode CLDR data
that Babel ships, so any country works without a hand-kept table. Pure: no I/O, so the solvers can
use it.
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from babel.core import Locale, UnknownLocaleError
from babel.numbers import (
    format_currency,
    get_currency_precision,
    get_territory_currencies,
    list_currencies,
)

_KNOWN = frozenset(list_currencies())


class UnknownCurrency(ValueError):
    pass


def is_currency(code: str) -> bool:
    return code in _KNOWN


def currency_for_country(country: str, on: date | None = None) -> str:
    """The currency legal tender in a country (ISO 3166-1 alpha-2) on a date: "FR" -> "EUR"."""
    codes = get_territory_currencies(country.upper(), on or date.today(), tender=True)
    if not codes:
        raise UnknownCurrency(f"no currency on record for country {country!r}")
    return str(codes[0])


def minor_digits(currency: str) -> int:
    """Decimal places of the currency's minor unit: USD 2, JPY 0, KWD 3."""
    _check(currency)
    return int(get_currency_precision(currency))


@dataclass(frozen=True, order=True)
class Money:
    minor: int  # in the currency's smallest unit
    currency: str  # ISO 4217

    def __post_init__(self) -> None:
        _check(self.currency)

    @classmethod
    def of(cls, amount: Decimal | int | float | str, currency: str) -> "Money":
        """From a major-unit amount: Money.of("12.5", "EUR") is 1250 cents; ("1200", "JPY") is
        1200 yen."""
        scale = Decimal(10) ** minor_digits(currency)
        minor = (Decimal(str(amount)) * scale).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return cls(int(minor), currency)

    @property
    def amount(self) -> Decimal:
        """In major units, at the currency's own precision."""
        return Decimal(self.minor).scaleb(-minor_digits(self.currency))

    def format(self, locale: str = "en", *, whole: bool = False) -> str:
        """For people: "€12.50", "¥1,200", in the reader's locale (a BCP 47 tag; else English).
        `whole` rounds to whole units ("$26"), for approximate amounts like a converted price."""
        try:
            loc = Locale.parse(locale.replace("-", "_"))
        except (UnknownLocaleError, ValueError):
            loc = Locale.parse("en")
        if not whole:
            return str(format_currency(self.amount, self.currency, locale=loc))
        pattern = re.sub(r"\.0+", "", str(loc.currency_formats["standard"].pattern).split(";")[0])
        rounded = self.amount.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return str(format_currency(rounded, self.currency, pattern, loc, currency_digits=False))

    def __str__(self) -> str:  # for logs and model-facing facts: "12.50 EUR"
        return f"{self.amount} {self.currency}"


def format_minor(minor: int, currency: str | None, locale: str = "en") -> str:
    """An amount in minor units for people, or the bare number when its currency is unknown."""
    return Money(minor, currency).format(locale) if currency else f"{minor:,}"


def _check(currency: str) -> None:
    if currency not in _KNOWN:
        raise UnknownCurrency(f"not an ISO 4217 currency: {currency!r}")
