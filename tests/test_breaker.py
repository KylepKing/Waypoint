from collections.abc import Iterator

import pytest

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.pipeline import matrix
from backend.pipeline.matrix import OsrmUnavailable


def test_opens_after_threshold_failures_then_half_opens() -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=3, reset_seconds=60, clock=lambda: now[0])
    for _ in range(2):
        breaker.failed()
    assert breaker.allow()  # two failures: still closed
    breaker.failed()
    assert not breaker.allow()
    now[0] = 59
    assert not breaker.allow()
    now[0] = 60
    assert breaker.allow()  # half-open: one call through
    breaker.failed()
    assert not breaker.allow()  # and that failure reopens it
    now[0] = 120
    assert breaker.allow()
    breaker.succeeded()
    breaker.failed()
    assert breaker.allow()  # a success reset the count


@pytest.fixture
def dead_osrm(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "DATABASE_URL": "postgresql+psycopg://u:p@localhost/db",
        "OPENROUTER_API_KEY": "sk-or-test",
        "OSRM_URL": "http://127.0.0.1:9",  # nothing listens on the discard port
        "OSRM_TIMEOUT_SECONDS": "2",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("dead_osrm")
def test_osrm_failures_open_its_breaker_and_then_fail_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker = CircuitBreaker(threshold=2, reset_seconds=60)
    points = [(20.0, 10.0), (20.001, 10.0)]
    dead = get_settings().osrm_url
    for _ in range(2):
        with pytest.raises(OsrmUnavailable, match="OSRM request failed: ConnectError"):
            matrix._fetch(dead, breaker, points)

    def must_not_run(*args: object) -> None:
        raise AssertionError("OSRM was called while its breaker was open")

    monkeypatch.setattr(matrix, "fetch_durations", must_not_run)
    with pytest.raises(OsrmUnavailable, match="breaker is open"):
        matrix._fetch(dead, breaker, points)


@pytest.mark.usefixtures("dead_osrm")
def test_each_graph_goes_to_its_own_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSRM_GRAPH", "riverland-latest")
    monkeypatch.setenv("OSRM_ROUTERS", '{"hillcountry-latest": "http://osrm-hills:5000"}')
    get_settings.cache_clear()
    assert matrix.router_url("riverland-latest") == "http://127.0.0.1:9"
    assert matrix.router_url("hillcountry-latest") == "http://osrm-hills:5000"
    # A graph nobody serves has no router: never OSRM_URL, whose roads would be the wrong ones.
    assert matrix.router_url("islands-latest") is None
    assert matrix.router_url(None) is None
