"""The Verifier around a fake provider: concurrency cap, cache by place and date with a TTL, the
circuit breaker, the run's deadline, and choosing the provider from settings."""

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date

import pytest

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.llm.extraction import Finding
from backend.llm.gateway import BudgetExceeded, Ledger
from backend.verification.providers.base import (
    Cancelled,
    Evidence,
    PlaceToCheck,
    ProviderNotConfigured,
    ProviderUnavailable,
    never,
)
from backend.verification.providers.noop import NoopProvider
from backend.verification.providers.places import PlacesProvider
from backend.verification.providers.web import WebProvider
from backend.verification.verifier import EvidenceCache, Verifier, provider_from_settings
from tests.harness.fake_llm import FakeLLM

ON = date(2031, 6, 4)
PLACES = [PlaceToCheck(f"p{i}", f"Place {i}", 10.0, 20.0, "Testville", "XX") for i in range(12)]
OPEN = Finding(status="open", confidence="high", evidence_quote="Open daily")


@dataclass
class FakeProvider:
    fail: set[str] = field(default_factory=set)
    budget_out: set[str] = field(default_factory=set)
    delay: float = 0.0
    name: str = "fake"
    calls: list[str] = field(default_factory=list)
    running: int = 0
    most_at_once: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        with self.lock:
            self.calls.append(place.place_id)
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        try:
            time.sleep(self.delay)
            if place.place_id in self.fail:
                raise ProviderUnavailable("down")
            if place.place_id in self.budget_out:
                raise BudgetExceeded("spent")
            return [
                Evidence(place.place_id, OPEN, "https://x.example", "x.example", "web", self.name)
            ]
        finally:
            with self.lock:
                self.running -= 1


def verifier(provider: FakeProvider, **kw: object) -> Verifier:
    breaker = kw.pop("breaker", CircuitBreaker(threshold=3, reset_seconds=60))
    return Verifier(provider, breaker=breaker, concurrency=5, **kw)  # type: ignore[arg-type]


def test_checks_every_place_at_most_five_at_once() -> None:
    provider = FakeProvider(delay=0.05)
    run = verifier(provider).run(PLACES, on=ON, ledger=Ledger())
    assert set(run.evidence) == {p.place_id for p in PLACES} and run.unverified == ()
    assert provider.most_at_once <= 5 and provider.most_at_once > 1


def test_results_are_cached_by_place_and_date_until_the_ttl() -> None:
    now = [0.0]
    provider = FakeProvider()
    v = verifier(provider, cache=EvidenceCache(3600, lambda: now[0]))
    v.run(PLACES[:2], on=ON, ledger=Ledger())
    v.run(PLACES[:2], on=ON, ledger=Ledger())
    assert len(provider.calls) == 2  # second run served from the cache
    v.run(PLACES[:2], on=date(2031, 6, 5), ledger=Ledger())
    assert len(provider.calls) == 4  # another date is another check
    now[0] = 3601
    v.run(PLACES[:2], on=ON, ledger=Ledger())
    assert len(provider.calls) == 6  # expired


def test_failed_places_are_unverified_and_the_breaker_stops_the_rest() -> None:
    provider = FakeProvider(fail={p.place_id for p in PLACES})
    breaker = CircuitBreaker(threshold=3, reset_seconds=60)
    run = Verifier(provider, breaker=breaker, concurrency=1).run(PLACES, on=ON, ledger=Ledger())
    assert run.evidence == {} and set(run.unverified) == {p.place_id for p in PLACES}
    assert len(provider.calls) == 3  # three failures opened the breaker; the rest were skipped
    again = Verifier(provider, breaker=breaker, concurrency=1).run(PLACES, on=ON, ledger=Ledger())
    assert again.skipped == "fake is failing" and len(provider.calls) == 3


def test_one_failure_doesnt_lose_the_others() -> None:
    provider = FakeProvider(fail={"p3"})
    run = verifier(provider).run(PLACES[:6], on=ON, ledger=Ledger())
    assert run.unverified == ("p3",) and len(run.evidence) == 5


def test_a_spent_budget_stops_further_checks() -> None:
    provider = FakeProvider(budget_out={"p0"})
    run = Verifier(provider, breaker=CircuitBreaker(3, 60), concurrency=1).run(
        PLACES[:4], on=ON, ledger=Ledger()
    )
    assert provider.calls == ["p0"] and set(run.unverified) == {"p0", "p1", "p2", "p3"}


def test_the_deadline_reports_slow_places_unverified_without_waiting() -> None:
    provider = FakeProvider(delay=1.0)
    started = time.monotonic()
    run = verifier(provider).run(PLACES[:5], on=ON, ledger=Ledger(), deadline_seconds=0.2)
    assert time.monotonic() - started < 0.8
    assert set(run.unverified) == {p.place_id for p in PLACES[:5]}


def test_noop_verifies_nothing_and_says_so() -> None:
    run = Verifier(NoopProvider(), breaker=CircuitBreaker(3, 60)).run(
        PLACES[:2], on=ON, ledger=Ledger()
    )
    assert run.skipped == "verification is off" and run.unverified == ("p0", "p1")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost/db")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    for key in ("GOOGLE_PLACES_API_KEY", "TAVILY_API_KEY", "BRAVE_API_KEY"):
        monkeypatch.setenv(key, "")
    get_settings.cache_clear()
    yield monkeypatch
    monkeypatch.undo()
    get_settings.cache_clear()


def configure(env: pytest.MonkeyPatch, **values: str) -> None:
    for key, value in values.items():
        env.setenv(key, value)
    get_settings.cache_clear()


def test_provider_from_settings(env: pytest.MonkeyPatch) -> None:
    llm = FakeLLM([])
    configure(env, VERIFICATION_ENABLED="false", VERIFICATION_PROVIDER="places")
    assert isinstance(provider_from_settings(llm), NoopProvider)
    configure(env, VERIFICATION_ENABLED="true", VERIFICATION_PROVIDER="noop")
    assert isinstance(provider_from_settings(llm), NoopProvider)

    configure(env, VERIFICATION_PROVIDER="places")
    with pytest.raises(ProviderNotConfigured, match="GOOGLE_PLACES_API_KEY"):
        provider_from_settings(llm)
    configure(env, GOOGLE_PLACES_API_KEY="g-key")
    assert isinstance(provider_from_settings(llm), PlacesProvider)

    configure(env, VERIFICATION_PROVIDER="web", WEB_SEARCH_PROVIDER="brave")
    with pytest.raises(ProviderNotConfigured, match="BRAVE_API_KEY"):
        provider_from_settings(llm)
    configure(env, BRAVE_API_KEY="b-key")
    web = provider_from_settings(llm)
    assert isinstance(web, WebProvider) and web.search == "brave"
    configure(env, WEB_SEARCH_PROVIDER="exa")
    with pytest.raises(ProviderNotConfigured, match="exa"):
        provider_from_settings(llm)


@dataclass
class SlowSteps:
    """Each check is several paid steps; it stops between steps once cancelled."""

    name: str = "slow"
    steps: int = 0

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        for _ in range(20):
            if cancelled():
                break
            self.steps += 1
            time.sleep(0.05)
        return [Evidence(place.place_id, OPEN, "https://x.example", "x.example", "web", self.name)]


def test_the_deadline_stops_checks_already_running_and_caches_nothing_partial() -> None:
    provider = SlowSteps()
    cache = EvidenceCache(3600)
    v = Verifier(provider, breaker=CircuitBreaker(3, 60), concurrency=2, cache=cache)
    run = v.run(PLACES[:2], on=ON, ledger=Ledger(), deadline_seconds=0.2)
    assert set(run.unverified) == {"p0", "p1"}
    time.sleep(0.3)  # let the cut-short threads notice and finish
    steps = provider.steps
    assert steps < 20  # far fewer than two full checks (40 steps)
    time.sleep(0.2)
    assert provider.steps == steps  # nothing still running
    assert cache.get(("slow", "p0", ON)) is None
