"""The verification stage (spec: runtime pipeline, "verify before solve").

Before every solve, the candidate stops this trip hasn't checked yet are checked live (Verifier)
and the evidence reconciled (backend/verification/reconciler.py), so the solver reads hours that
already include any corroborated closure or change. A re-solve (the agent's next try, widening,
relaxing) only checks what is new; the Verifier's cache covers repeats across trips. Hotels
aren't checked: they have no opening hours to correct.

Limits per trip: at most VERIFY_MAX_PLACES stops are checked (places the traveler named first,
then in the order retrieval found them), and one round waits at most VERIFY_DEADLINE_SECONDS, less
when the trip's time budget is short.

Places we have no hours for (most of a city built on demand) are looked up the same way, with
the provider told that only hours will do (PlaceToCheck.needs_hours); corroborated hours are
kept as the place's own (the reconciler). A lookup that finds nothing is remembered
(places.hours_checked_at), and the place isn't looked up again for HOURS_LOOKUP_RETRY_DAYS: it is
planned at typical hours, flagged (backend/retrieval/typical_hours.py).

What couldn't be checked is recorded, never assumed fine: the provider isn't configured or is
switched off, its breaker is open, it failed, the round ran out of time, or the trip's cap was
reached. If any stop in the final plan is among those, the plan is degraded (stage
"verification"); a stop that was checked but about which nothing was found is just not verified.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

import psycopg

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.harness.tools import TripState
from backend.llm.gateway import ChatClient, Ledger
from backend.verification.providers.base import PlaceToCheck, ProviderNotConfigured
from backend.verification.reconciler import Flag, PlaceOutcome, reconcile
from backend.verification.verifier import EvidenceCache, Verifier, provider_from_settings

logger = logging.getLogger(__name__)


# A reconciler flag, or hours_unconfirmed: no hours could be found, so the stop is planned at
# typical hours for its kind of place (8b.5).
StopFlag = Flag | Literal["hours_unconfirmed"]


@dataclass(frozen=True)
class StopCheck:
    """What the traveler is told about one stop."""

    checked: bool  # a live check ran (it may have found nothing)
    verified: bool = False  # confirmed open, or its hours corrected or found, by a live check
    flag: StopFlag | None = None  # check before going: something may have changed, or no hours
    sources: tuple[str, ...] = ()


@dataclass
class VerifyStage:
    verifier: Verifier | None
    unavailable: str | None = None  # why verification can't run at all
    max_places: int = field(default_factory=lambda: get_settings().verify_max_places)
    deadline_seconds: float = field(default_factory=lambda: get_settings().verify_deadline_seconds)
    # Of those, places with no hours looked up (named places first): a live Ljubljana trip looked
    # up 13 and kept none, at about three page reads each.
    max_lookups: int = field(default_factory=lambda: get_settings().hours_lookup_max_places)
    lookups: int = 0
    not_looked_up: set[str] = field(default_factory=set)  # given typical hours unchecked
    checked: set[str] = field(default_factory=set)  # every stop given its one chance
    unverified: set[str] = field(default_factory=set)  # stops that couldn't be checked
    outcomes: dict[str, PlaceOutcome] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)  # why, each reason once

    @classmethod
    def from_settings(
        cls, llm: ChatClient, *, breakers: dict[str, CircuitBreaker], cache: EvidenceCache
    ) -> "VerifyStage":
        """A stage for one trip. `llm` is the trip's own client, so extraction calls are recorded
        against it; `breakers` and `cache` are the worker's, shared by every trip."""
        try:
            provider = provider_from_settings(llm)
        except ProviderNotConfigured as exc:
            logger.warning("verification is not configured: %s", exc)
            return cls(None, unavailable=str(exc))
        breaker = breakers.setdefault(provider.name, CircuitBreaker.from_settings())
        return cls(Verifier(provider, breaker=breaker, cache=cache))

    def before_solve(
        self,
        state: TripState,
        ledger: Ledger,
        seconds_left: float,
        event: Callable[[str, str], object],
    ) -> None:
        """Check and reconcile the pool's stops not yet checked. Never raises for a provider or
        database failure: those stops are just unverified."""
        named = [pid for pid in state.must_include if pid in state.stops]
        pool = [*named, *(pid for pid in state.stops if pid not in state.must_include)]
        pending = [pid for pid in pool if pid not in self.checked and pid not in state.avoid]
        if not pending:
            return
        hourless = state.repo.hourless(pending)
        retry_after = timedelta(days=get_settings().hours_lookup_retry_days)
        recently = {
            pid
            for pid, at in hourless.items()
            if at is not None and datetime.now(UTC) - at < retry_after
        }
        # Looked up lately and nothing found, or past the trip's few hour lookups (they rarely find
        # anything): typical hours, flagged. Not a failed check, so the plan isn't degraded for it.
        lookups = [pid for pid in pending if pid in hourless and pid not in recently]
        allowed = max(0, self.max_lookups - self.lookups)
        skipped = recently | set(lookups[allowed:])
        self.lookups += min(len(lookups), allowed)
        if skipped:
            self.checked.update(skipped)
            self.not_looked_up.update(skipped)
            pending = [pid for pid in pending if pid not in skipped]
            if not pending:
                return
        room = max(0, self.max_places - len(self.checked - self.not_looked_up))
        batch, over = pending[:room], pending[room:]
        self.checked.update(pending)
        if over:
            self._fail(over, f"only {self.max_places} stops are checked per trip")
        if not batch:
            return
        if self.verifier is None:
            self._fail(batch, f"verification is unavailable: {self.unavailable}")
            event("verified", f"skipped {len(batch)} stops: {self.unavailable}")
            return
        deadline = min(self.deadline_seconds, seconds_left)
        if deadline <= 0:
            self._fail(batch, "no time left to verify")
            event("verified", f"skipped {len(batch)} stops: no time left")
            return

        c = state.constraints
        dates = [c.start_date + timedelta(days=i) for i in range(c.nights)]
        identities = state.repo.identities(batch)
        places = [
            PlaceToCheck(
                p.id,
                p.name,
                p.lat,
                p.lon,
                p.city,
                p.country,
                p.address,
                p.website,
                needs_hours=pid in hourless,
            )
            for pid in batch
            if (p := identities.get(pid)) is not None
        ]
        run = self.verifier.run(places, on=c.start_date, ledger=ledger, deadline_seconds=deadline)
        if run.unverified:
            reason = run.skipped or "the verification provider failed or ran out of time"
            self._fail(run.unverified, reason)
        try:
            result = reconcile(state.repo.conn, run.evidence, candidates=pool, dates=dates)
        except psycopg.Error as exc:
            logger.warning("couldn't record verification findings: %s", exc)
            self._fail(run.evidence, f"couldn't record verification findings: {exc}")
            return
        self.outcomes.update(result.places)
        looked_up = [
            p.place_id for p in places if p.needs_hours and p.place_id not in run.unverified
        ]
        try:
            state.repo.mark_hours_checked(looked_up)
        except psycopg.Error as exc:
            logger.warning("couldn't record hour lookups: %s", exc)
        states = [o.state for o in result.places.values()]
        found = ", ".join(f"{states.count(s)} {s}" for s in dict.fromkeys(states))
        event(
            "verified",
            f"checked {len(run.evidence)} of {len(batch)} stops: {found or 'nothing found'}",
        )

    def stop_checks(self, place_ids: set[str]) -> dict[str, StopCheck]:
        checks = {}
        for pid in place_ids:
            o = self.outcomes.get(pid)
            checked = pid in self.checked and pid not in self.unverified
            if o is None:
                checks[pid] = StopCheck(checked)
            else:
                verified = o.state in ("verified", "changed", "found")
                checks[pid] = StopCheck(checked, verified, o.flag, o.sources)
        return checks

    def degraded_reason(self, place_ids: set[str]) -> str | None:
        """Why some of these (the plan's stops) went unverified, or None if none did."""
        missing = place_ids & self.unverified
        if not missing:
            return None
        why = "; ".join(self.problems)
        return f"{len(missing)} of {len(place_ids)} stops couldn't be verified ({why})"

    def _fail(self, place_ids: Iterable[str], reason: str) -> None:
        self.unverified.update(place_ids)
        if reason not in self.problems:
            self.problems.append(reason)
