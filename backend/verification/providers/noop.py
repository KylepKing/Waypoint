"""The null provider (spec: Null object): verification off, or not configured. Finds nothing, so
every place stays unverified without conditionals at every call site."""

from dataclasses import dataclass
from datetime import date

from backend.llm.gateway import Ledger
from backend.verification.providers.base import Cancelled, Evidence, PlaceToCheck, never


@dataclass(frozen=True)
class NoopProvider:
    name: str = "noop"

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        return []
