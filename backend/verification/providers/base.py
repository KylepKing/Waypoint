"""The VerificationProvider interface (spec: Strategy pattern) and what providers return.

A provider checks one place at a time and returns evidence: validated `Finding`s, each with where
it came from. It never writes anything; deciding what evidence may change, and when, is the
reconciler's job (spec rules 4 and 5, Phase 8.3), which is why every piece of evidence says what
kind of source it is (the venue's own site counts for more than a third-party page).

Providers take any place in any city or country: a name, coordinates, the city and its country
code, and the place's own website if known. Nothing here assumes a region or a language.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol
from urllib.parse import urlsplit

from backend.llm.extraction import Finding
from backend.llm.gateway import Ledger

SourceKind = Literal["own_site", "places_api", "web"]


@dataclass(frozen=True)
class PlaceToCheck:
    place_id: str
    name: str
    lat: float
    lon: float
    city: str
    country: str  # ISO 3166-1 alpha-2
    address: str | None = None
    website: str | None = None  # the place's own site, e.g. from OSM's `website` tag
    needs_hours: bool = False  # we have no hours for it: a finding is only useful with hours


@dataclass(frozen=True)
class Evidence:
    place_id: str
    finding: Finding
    source_url: str
    source_domain: str
    source_kind: SourceKind
    provider: str


class ProviderUnavailable(RuntimeError):
    """The provider's service failed or timed out. Counts against its circuit breaker."""


class ProviderNotConfigured(RuntimeError):
    """The configured provider can't run (no API key, unknown search backend)."""


Cancelled = Callable[[], bool]  # true once the result is no longer wanted (the run's deadline)


def never() -> bool:
    return False


class VerificationProvider(Protocol):
    @property
    def name(self) -> str: ...

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        """What this provider can find about `place`, as of `on`. Empty when it finds nothing.
        Raises ProviderUnavailable when its service fails; LLM spend goes on `ledger`. A provider
        that makes several calls checks `cancelled` before each, and stops (returning what it has)
        once it's true, so nothing is spent on a result that will be thrown away."""
        ...


def domain_of(url: str) -> str:
    """The host, lowercased, without a leading "www." (https://www.Example.org/a -> example.org)."""
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")
