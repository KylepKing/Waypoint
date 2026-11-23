"""Running a provider over a candidate set (spec: verification layer, operational limits).

    Verifier(provider).run(places, on=date, ledger=...) -> VerificationRun

- Concurrency cap (VERIFY_CONCURRENCY, 5): places are checked in parallel threads.
- Cache by provider, place and date, for VERIFY_CACHE_TTL_SECONDS (a few hours), in memory: one
  EvidenceCache (and breaker) per worker process, shared by every job's Verifier. Empty results
  are cached too.
- A circuit breaker per provider: a failing provider is skipped entirely, at once, until it resets.
- A deadline for the whole run: places not checked by then are reported unverified, never awaited.

A place that couldn't be checked is listed in `unverified`, never treated as confirmed: the
harness (Phase 8.4) marks those stops unverified and the trip degraded.
"""

import logging
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.llm.extraction import Finding
from backend.llm.gateway import BudgetExceeded, ChatClient, Ledger
from backend.verification.providers.base import (
    Evidence,
    PlaceToCheck,
    ProviderNotConfigured,
    ProviderUnavailable,
    VerificationProvider,
)
from backend.verification.providers.noop import NoopProvider

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VerificationRun:
    evidence: dict[str, list[Evidence]]  # place id -> what was found (possibly nothing)
    unverified: tuple[str, ...]  # place ids that couldn't be checked
    skipped: str | None = None  # why the whole run was skipped, if it was


@dataclass
class Verifier:
    provider: VerificationProvider
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker.from_settings)
    concurrency: int = field(default_factory=lambda: get_settings().verify_concurrency)
    cache: "EvidenceCache" = field(default_factory=lambda: EvidenceCache())

    def run(
        self,
        places: Sequence[PlaceToCheck],
        *,
        on: date,
        ledger: Ledger,
        deadline_seconds: float | None = None,
    ) -> VerificationRun:
        if isinstance(self.provider, NoopProvider):
            return VerificationRun({}, tuple(p.place_id for p in places), "verification is off")
        if not self.breaker.allow():
            return VerificationRun(
                {}, tuple(p.place_id for p in places), f"{self.provider.name} is failing"
            )
        found: dict[str, list[Evidence]] = {}
        # Set when the breaker opens, the trip's budget runs out or the deadline passes. Checks
        # already running see it too (`cancelled`) and stop spending: their result would be
        # thrown away.
        stop = threading.Event()

        def one(place: PlaceToCheck) -> None:
            if stop.is_set():
                return
            cached = self._cached(place.place_id, on)
            if cached is not None:
                found[place.place_id] = cached
                return
            if not self.breaker.allow():
                stop.set()
                return
            try:
                evidence = self.provider.check(place, on, ledger, cancelled=stop.is_set)
            except ProviderUnavailable as exc:
                logger.warning("%s failed for %s: %s", self.provider.name, place.name, exc)
                self.breaker.failed()
                return
            except BudgetExceeded:
                stop.set()
                return
            self.breaker.succeeded()
            if stop.is_set():
                return  # cut short: partial evidence is neither cached nor reported
            self._store(place.place_id, on, evidence)
            found[place.place_id] = evidence

        pool = ThreadPoolExecutor(max_workers=self.concurrency)
        futures = [pool.submit(one, p) for p in places]
        wait(futures, timeout=deadline_seconds, return_when=FIRST_EXCEPTION)
        stop.set()  # past the deadline: anything still running reports nothing
        pool.shutdown(wait=False, cancel_futures=True)
        checked = dict(found)  # a snapshot: late threads can't change the result
        unverified = tuple(p.place_id for p in places if p.place_id not in checked)
        return VerificationRun(checked, unverified)

    def _cached(self, place_id: str, on: date) -> list[Evidence] | None:
        return self.cache.get((self.provider.name, place_id, on))

    def _store(self, place_id: str, on: date, evidence: list[Evidence]) -> None:
        self.cache.put((self.provider.name, place_id, on), evidence)


@dataclass
class EvidenceCache:
    """Evidence by provider, place and date, kept for `ttl_seconds`. Thread-safe, so one per
    worker process can back every trip's Verifier (each trip builds its own provider, so its model
    calls are recorded against that trip)."""

    ttl_seconds: float = field(default_factory=lambda: get_settings().verify_cache_ttl_seconds)
    clock: Callable[[], float] = time.monotonic
    _entries: dict[tuple[str, str, date], tuple[float, list[Evidence]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def get(self, key: tuple[str, str, date]) -> list[Evidence] | None:
        with self._lock:
            hit = self._entries.get(key)
        if hit is None or self.clock() - hit[0] > self.ttl_seconds:
            return None
        return hit[1]

    def put(self, key: tuple[str, str, date], evidence: list[Evidence]) -> None:
        with self._lock:
            self._entries[key] = (self.clock(), evidence)


@dataclass
class SharedEvidenceCache(EvidenceCache):
    """The in-memory cache backed by Postgres (`evidence_cache`, decision 13 finding 3), so every
    worker process and restart shares what was found: a popular city's stops aren't looked up
    again by each worker. Memory answers first; the database fills it; a write goes to both.
    A database problem only costs the sharing, never the trip."""

    connect: Callable[[], AbstractContextManager[psycopg.Connection[Any]]] | None = None

    def get(self, key: tuple[str, str, date]) -> list[Evidence] | None:
        hit = super().get(key)
        if hit is not None or self.connect is None:
            return hit
        provider, place_id, on = key
        try:
            with self.connect() as conn:
                row = conn.execute(
                    "SELECT evidence FROM evidence_cache WHERE provider = %s AND place_id = %s"
                    " AND on_date = %s AND cached_at > now() - make_interval(secs => %s)",
                    (provider, place_id, on, self.ttl_seconds),
                ).fetchone()
        except psycopg.Error:
            logger.warning("evidence cache read failed", exc_info=True)
            return None
        if row is None:
            return None
        try:
            evidence = [_evidence(item) for item in row[0]]
        except (KeyError, TypeError, ValueError):
            return None  # an older shape: look it up again
        super().put(key, evidence)
        return evidence

    def put(self, key: tuple[str, str, date], evidence: list[Evidence]) -> None:
        super().put(key, evidence)
        if self.connect is None:
            return
        provider, place_id, on = key
        try:
            with self.connect() as conn:
                conn.execute(
                    "INSERT INTO evidence_cache (provider, place_id, on_date, evidence)"
                    " VALUES (%s, %s, %s, %s) ON CONFLICT (provider, place_id, on_date)"
                    " DO UPDATE SET evidence = EXCLUDED.evidence, cached_at = now()",
                    (provider, place_id, on, Jsonb([_plain(e) for e in evidence])),
                )
                conn.commit()
        except psycopg.Error:
            logger.warning("evidence cache write failed", exc_info=True)


def _plain(e: Evidence) -> dict[str, Any]:
    return {
        "place_id": e.place_id,
        "finding": e.finding.model_dump(mode="json"),
        "source_url": e.source_url,
        "source_domain": e.source_domain,
        "source_kind": e.source_kind,
        "provider": e.provider,
    }


def _evidence(item: dict[str, Any]) -> Evidence:
    return Evidence(
        place_id=item["place_id"],
        finding=Finding.model_validate(item["finding"]),
        source_url=item["source_url"],
        source_domain=item["source_domain"],
        source_kind=item["source_kind"],
        provider=item["provider"],
    )


def provider_from_settings(llm: ChatClient) -> VerificationProvider:
    """The provider the settings ask for. Raises ProviderNotConfigured when it can't run, so the
    harness can say verification was skipped rather than pretend it happened."""
    from backend.verification.providers.places import PlacesProvider
    from backend.verification.providers.web import WebProvider

    settings = get_settings()
    if not settings.verification_enabled or settings.verification_provider == "noop":
        return NoopProvider()
    if settings.verification_provider == "places":
        if settings.google_places_api_key is None:
            raise ProviderNotConfigured("VERIFICATION_PROVIDER=places needs GOOGLE_PLACES_API_KEY")
        return PlacesProvider(settings.google_places_api_key.get_secret_value())
    keys = {"tavily": settings.tavily_api_key, "brave": settings.brave_api_key}
    if settings.web_search_provider not in keys:
        raise ProviderNotConfigured(f"web search via {settings.web_search_provider} isn't built")
    key = keys[settings.web_search_provider]
    if key is None:
        name = f"{settings.web_search_provider.upper()}_API_KEY"
        raise ProviderNotConfigured(f"VERIFICATION_PROVIDER=web needs {name}")
    return WebProvider(llm, settings.web_search_provider, key.get_secret_value())  # type: ignore[arg-type]
