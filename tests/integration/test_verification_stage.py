"""Verification wired into the harness: checked before solving, applied before the solver reads
hours, stops marked verified or flagged, and a provider that dies degrades the plan instead of
failing it (spec: Phase 7 done-when). Real database and solver, scripted model, fake provider."""

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import psycopg

from backend.breaker import CircuitBreaker
from backend.harness.orchestrator import plan_request
from backend.harness.verify import VerifyStage
from backend.llm.extraction import Finding
from backend.llm.gateway import Ledger
from backend.retrieval.repository import PlaceRepository
from backend.verification.providers.base import (
    Cancelled,
    Evidence,
    PlaceToCheck,
    ProviderUnavailable,
    SourceKind,
    never,
)
from backend.verification.verifier import EvidenceCache, Verifier
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, REQUEST, search
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import straight_line_times

OPEN = Finding(status="open", confidence="medium", evidence_quote="Open daily")
CLOSED = Finding(status="permanently_closed", confidence="high", evidence_quote="We have closed")


@dataclass
class FakeProvider:
    """Finds what it's told about each place by name; "open" for the rest, or fails."""

    findings: dict[str, list[tuple[Finding, str, SourceKind]]] = field(default_factory=dict)
    dead: bool = False
    name: str = "fake"
    checked: list[str] = field(default_factory=list)

    def check(
        self, place: PlaceToCheck, on: date, ledger: Ledger, cancelled: Cancelled = never
    ) -> list[Evidence]:
        self.checked.append(place.name)
        if self.dead:
            raise ProviderUnavailable("connection refused")
        found = self.findings.get(place.name, [(OPEN, "guide.example", "web")])
        return [
            Evidence(place.place_id, f, f"https://{domain}/{place.name}", domain, kind, self.name)
            for f, domain, kind in found
        ]


def stage(provider: FakeProvider, **kw: Any) -> VerifyStage:
    breaker = CircuitBreaker(threshold=3, reset_seconds=60)
    return VerifyStage(Verifier(provider, breaker=breaker, cache=EvidenceCache()), **kw)


def script(*more: Any) -> FakeLLM:
    return FakeLLM(
        [
            as_json(PARSED),
            tools(search("jazz", "venue"), search("history", "attraction")),
            tools(search("food", "restaurant"), search("quiet", "hotel")),
            tools(("solve_itinerary", {})),
            *more,
            text("The itinerary is ready."),
            text("Two days of jazz and history."),
        ]
    )


def plan(
    conn: psycopg.Connection[Any], verification: VerifyStage, llm: FakeLLM | None = None
) -> Any:
    return plan_request(
        REQUEST,
        llm or script(),
        PlaceRepository(conn, TopicEmbedder()),
        straight_line_times(conn),
        today=date(2031, 6, 1),
        verification=verification,
    )


def planned(outcome: Any) -> dict[str, str]:
    """Planned stop names -> ids."""
    return {outcome.names[s.place_id]: s.place_id for d in outcome.result.days for s in d.stops}


def test_every_stop_checked_open_is_verified_and_the_plan_stays_full(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    provider = FakeProvider()
    outcome = plan(conn, stage(provider))
    assert (outcome.status, outcome.mode, outcome.fallbacks) == ("planned", "full", [])
    stops = planned(outcome)
    assert "Old Harbour Museum" in stops
    assert stops and all(outcome.checks[pid].verified for pid in stops.values())
    assert "Lakeside Inn" not in provider.checked  # hotels have no hours to check
    assert [e[0] for e in outcome.events] == [
        "parsed",
        "verified",
        "retrieved",
        "solved",
        "rendered",
    ]
    logged = conn.execute("SELECT count(*) FROM verifications WHERE finding = 'open'").fetchone()
    assert logged is not None and logged[0] == len(provider.checked)


def test_a_corroborated_closure_is_applied_before_the_solver_reads_hours(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    provider = FakeProvider({"Old Harbour Museum": [(CLOSED, "harbourmuseum.example", "own_site")]})
    outcome = plan(conn, stage(provider))
    assert outcome.status == "planned" and outcome.mode == "full"
    assert "Old Harbour Museum" not in planned(outcome)
    closed = conn.execute(
        "SELECT count(*) FROM opening_hours_exceptions WHERE source = 'verification' AND is_closed"
    ).fetchone()
    assert closed == (2,)  # both trip days


def test_weak_evidence_keeps_the_stop_but_flags_it(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    rumour = Finding(status="permanently_closed", confidence="medium", evidence_quote="Closed?")
    provider = FakeProvider({"Blue Note Cellar": [(rumour, "forum.example", "web")]})
    outcome = plan(conn, stage(provider))
    assert outcome.mode == "full"
    club = planned(outcome)["Blue Note Cellar"]
    check = outcome.checks[club]
    assert (check.verified, check.flag) == (False, "may_be_closed")
    assert check.sources == ("https://forum.example/Blue Note Cellar",)


def test_a_dead_provider_degrades_the_plan_instead_of_failing_it(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    outcome = plan(conn, stage(FakeProvider(dead=True)))
    assert (outcome.status, outcome.mode) == ("planned", "degraded")
    assert outcome.fallbacks == ["verification"]
    assert outcome.failure_reason.startswith(f"{len(planned(outcome))} of")
    assert "couldn't be verified" in outcome.failure_reason
    assert not any(c.checked or c.verified for c in outcome.checks.values())


def test_an_unconfigured_provider_degrades_the_plan_and_says_why(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    missing = VerifyStage(None, unavailable="VERIFICATION_PROVIDER=web needs TAVILY_API_KEY")
    outcome = plan(conn, missing)
    assert (outcome.status, outcome.mode, outcome.fallbacks) == (
        "planned",
        "degraded",
        ["verification"],
    )
    assert "needs TAVILY_API_KEY" in outcome.failure_reason


def test_stops_past_the_trips_cap_are_unverified_named_places_first(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    provider = FakeProvider()
    outcome = plan(conn, stage(provider, max_places=1))
    assert provider.checked == ["Blue Note Cellar"]  # the place the traveler named
    assert outcome.mode == "degraded" and "only 1 stops are checked" in outcome.failure_reason
    assert outcome.checks[planned(outcome)["Blue Note Cellar"]].verified


def test_a_re_solve_checks_only_what_is_new(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    provider = FakeProvider()
    # A second solve after one more search: only the newly found places get checked.
    plan(
        conn,
        stage(provider),
        script(tools(search("museum", "venue")), tools(("solve_itinerary", {}))),
    )
    assert provider.checked and len(provider.checked) == len(set(provider.checked))
