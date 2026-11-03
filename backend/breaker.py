"""A circuit breaker per external dependency (spec: degradation and fallback, implementation).

Three consecutive failures open it for 60 seconds (CIRCUIT_BREAKER_THRESHOLD and _RESET_SECONDS),
so a dead dependency is skipped at once instead of timing out on every request. After that it is
half-open: one call goes through, and its result closes or reopens it. Callers raise their own
error when `allow()` says no, so each dependency keeps the exception its callers already handle.

One breaker per dependency per process: the worker builds them once, so every job sees the same
failures.
"""

import time
from collections.abc import Callable

from backend.config import get_settings


class CircuitBreaker:
    def __init__(
        self, threshold: int, reset_seconds: float, clock: Callable[[], float] = time.monotonic
    ):
        self.threshold, self.reset_seconds, self._clock = threshold, reset_seconds, clock
        self.failures = 0
        self.opened_at: float | None = None

    @classmethod
    def from_settings(cls) -> "CircuitBreaker":
        settings = get_settings()
        return cls(settings.circuit_breaker_threshold, settings.circuit_breaker_reset_seconds)

    def allow(self) -> bool:
        """False while open. Once reset_seconds have passed, half-open: lets one call through."""
        if self.opened_at is None:
            return True
        if self._clock() - self.opened_at < self.reset_seconds:
            return False
        self.opened_at = None
        return True

    def succeeded(self) -> None:
        self.failures, self.opened_at = 0, None

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = self._clock()
