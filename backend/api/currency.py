"""The traveler's home currency, and prices shown with it (DECISIONS.md decision 9).

Home currency, first match wins:
1. the one they chose (`home_currency` in the request), and then remembered in a cookie
2. that cookie, from an earlier visit
3. the region in their browser's language settings (`Accept-Language: en-GB` -> GBP)
4. the country the hosting edge reports from their IP address (EDGE_COUNTRY_HEADER), which says
   where they are now, not where they're from: a traveler abroad would get the wrong one, so it
   ranks below their own settings
5. the likeliest region for their language alone (`fr` -> France -> EUR)
None when nothing says. The trip then shows its destination's currency only.

Display: every price in its own (the destination's) currency, and when the home currency differs
and there are rates, the approximate equivalent rounded to whole units: "€24.00 (≈ $26)". Any
response showing an equivalent carries the rate date and the source's attribution, as its terms
require.
"""

from decimal import Decimal

from babel.core import Locale, UnknownLocaleError, get_global

from backend.api.schemas import HomeAmount, MoneyView
from backend.money import Money, UnknownCurrency, currency_for_country, is_currency
from backend.rates import RateTable

COOKIE = "waypoint_home_currency"


def detect_home_currency(
    *,
    chosen: str | None = None,
    cookie: str | None = None,
    accept_language: str | None = None,
    edge_country: str | None = None,
) -> tuple[str | None, str]:
    """(currency, where it came from): chosen, cookie, language region, edge, language, none."""
    for code, source in ((chosen, "chosen"), (cookie, "cookie")):
        if code and is_currency(code.strip().upper()):
            return code.strip().upper(), source
    tags = _languages(accept_language)
    for tag in tags:
        if (region := _region(tag)) and (currency := _currency(region)):
            return currency, "language_region"
    if edge_country and (currency := _currency(edge_country.strip())):
        return currency, "edge"
    for tag in tags:
        likely = get_global("likely_subtags").get(tag.split("-")[0].lower())
        if likely and (currency := _currency(str(likely).split("_")[-1])):
            return currency, "language"
    return None, "none"


def reader_locale(accept_language: str | None) -> str:
    """The reader's preferred locale that Babel knows, for formatting amounts; else English."""
    for tag in _languages(accept_language):
        try:
            Locale.parse(tag.replace("-", "_"))
        except (UnknownLocaleError, ValueError):
            continue
        return tag
    return "en"


def money_view(
    minor: int | None,
    currency: str | None,
    *,
    home: str | None,
    rates: RateTable | None,
    locale: str,
) -> MoneyView | None:
    """An amount for display, with its home-currency equivalent when that differs and converts."""
    if minor is None or currency is None:
        return None
    money = Money(minor, currency)
    shown = money.format(locale)
    equivalent = None
    if home and home != currency and rates is not None and rates.can_convert(currency, home):
        converted = rates.convert(money, home)
        equivalent = HomeAmount(
            amount_minor=converted.minor,
            currency=home,
            display=f"≈ {converted.format(locale, whole=True)}",
        )
    text = f"{shown} ({equivalent.display})" if equivalent else shown
    return MoneyView(
        amount_minor=minor, currency=currency, display=shown, home=equivalent, text=text
    )


def _languages(header: str | None) -> list[str]:
    """Language tags from an Accept-Language header, most preferred first."""
    weighted = []
    for i, part in enumerate((header or "").split(",")):
        tag, _, params = part.strip().partition(";")
        if not tag or tag == "*":
            continue
        q = Decimal(1)
        if params.strip().startswith("q="):
            try:
                q = Decimal(params.strip()[2:])
            except ArithmeticError:
                continue
        weighted.append((-q, i, tag.strip()))
    return [tag for _, _, tag in sorted(weighted)]


def _region(tag: str) -> str | None:
    """The region subtag of a language tag: en-GB -> GB, zh-Hant-TW -> TW, es-419 -> None."""
    for sub in tag.replace("_", "-").split("-")[1:]:
        if len(sub) == 2 and sub.isalpha():
            return sub.upper()
    return None


def _currency(country: str) -> str | None:
    try:
        return currency_for_country(country)
    except (UnknownCurrency, ValueError):
        return None
