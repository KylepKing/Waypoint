"""Applying verification evidence to the plan's data (spec: rules 4 and 5, the reconciler).

    reconcile(conn, evidence, candidates=place ids, dates=trip dates) -> Reconciliation

Bounded blast radius (rule 4): evidence may only touch a place that is in the database and in this
trip's candidate set, and only its status or hours on the trip's dates. Anything else is rejected
before it is looked at. The only rows written are `opening_hours_exceptions` (source
'verification'), never `opening_hours`, plus one `verifications` row per finding, applied or not:
the audit trail that makes runs replayable.

Corroboration (rule 5), per place:
- High-confidence evidence from the venue's own site decides on its own.
- Otherwise a closure, or new hours, needs two independent sources (different domains, neither
  low-confidence) agreeing, and no independent source saying it's open as usual.
- Anything weaker is a flag for the traveler, not a change.
- New hours only change the dates whose weekday the source lists: a weekday it doesn't mention is
  left as it was, since omitting a day isn't proof the place is shut.

Hours for a place we have none for (8b.5): OSM had no hours, so there is nothing to overwrite.
Corroborated hours (the venue's own site with high confidence, or two independent solid sources
agreeing on the trip's dates, and no solid source saying it's closed) become the place's own
weekly hours, `opening_hours` rows with source 'verification' and the finding behind them, so
the next trip doesn't pay for them again (decision 11). The one exception to "only exceptions on
the trip's dates", and only for such places. Google Places hours may not be stored (its terms
allow brief caching only), so when they are all the support, they apply to the trip's dates as
exceptions, like any other change.

Flags are codes, not sentences, so the interface can say them in the traveler's language.
"""

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, time
from typing import Any, Literal

import psycopg

from backend.verification.providers.base import Evidence

CLOSED = ("permanently_closed", "temporarily_closed")

State = Literal["closed", "changed", "found", "verified", "flagged", "unconfirmed"]
Flag = Literal["may_be_closed", "hours_may_have_changed"]
Windows = tuple[tuple[time, time], ...]  # one date's windows, sorted


@dataclass(frozen=True)
class PlaceOutcome:
    place_id: str
    # closed / changed / found (hours for a place that had none): applied; verified: confirmed
    # open; the rest change nothing
    state: State
    flag: Flag | None = None
    sources: tuple[str, ...] = ()  # URLs behind the state or flag, for the traveler to check


@dataclass(frozen=True)
class Reconciliation:
    places: dict[str, PlaceOutcome] = field(default_factory=dict)
    rejected: int = 0  # findings outside the blast radius: not logged, not applied


def reconcile(
    conn: psycopg.Connection[Any],
    evidence: Mapping[str, Sequence[Evidence]],
    *,
    candidates: Iterable[str],
    dates: Sequence[date],
) -> Reconciliation:
    """Log every finding, apply the corroborated ones as exceptions on `dates`, and say what
    happened to each place that had evidence. One transaction."""
    allowed = _known_places(conn, set(candidates))
    kept: dict[str, list[Evidence]] = {}
    rejected = 0
    for place_id, items in evidence.items():
        for e in items:
            if place_id in allowed and e.place_id == place_id:
                kept.setdefault(place_id, []).append(e)
            else:
                rejected += 1

    outcomes: dict[str, PlaceOutcome] = {}
    with conn.transaction():
        hourless = _hourless(conn, set(kept))
        for place_id, items in kept.items():
            decision = _decide(items, dates)
            if place_id in hourless and decision.state in ("verified", "changed", "unconfirmed"):
                decision = _found(items, dates) or decision
            writes = decision.rows is not None or decision.weekly is not None
            applied = {id(e) for e in decision.support} if writes else set()
            logged = [(_log(conn, e, applied=id(e) in applied), e) for e in items]
            if decision.weekly is not None:
                _keep_hours(conn, place_id, decision.weekly, logged, applied)
            elif decision.rows is not None or decision.state == "verified":
                _replace_exceptions(conn, place_id, dates, decision.rows or {}, logged, applied)
            outcomes[place_id] = PlaceOutcome(
                place_id,
                decision.state,
                decision.flag,
                tuple(e.source_url for e in decision.support),
            )
    return Reconciliation(outcomes, rejected)


@dataclass(frozen=True)
class _Decision:
    state: State
    support: tuple[Evidence, ...] = ()
    flag: Flag | None = None
    # Exceptions to write: date -> windows, () meaning closed. None: write nothing.
    rows: dict[date, Windows] | None = None
    # Weekly hours to keep for a place that had none: (weekday, opens, closes). None: none.
    weekly: tuple[tuple[int, time, time], ...] | None = None


def _decide(items: Sequence[Evidence], dates: Sequence[date]) -> _Decision:
    own = [e for e in items if e.source_kind == "own_site" and e.finding.confidence == "high"]
    if own:
        return _apply(own[0], (own[0],), dates)

    solid = [e for e in items if e.finding.confidence != "low"]
    open_ = [e for e in solid if e.finding.status == "open"]
    closures = [e for e in solid if e.finding.status in CLOSED]
    if _independent(closures) and not open_:
        return _apply(closures[0], tuple(closures), dates)

    changes = [e for e in solid if e.finding.status == "hours_changed"]
    groups: dict[tuple[Windows | None, ...], list[Evidence]] = {}
    for e in changes:
        groups.setdefault(tuple(_windows_on(e, d) for d in dates), []).append(e)
    agreeing = [g for g in groups.values() if _independent(g)]
    if agreeing and not open_ and not closures:
        return _apply(agreeing[0][0], tuple(agreeing[0]), dates)

    weak_closures = [e for e in items if e.finding.status in CLOSED]
    if weak_closures:
        return _Decision("flagged", tuple(weak_closures), "may_be_closed")
    weak_changes = [e for e in items if e.finding.status == "hours_changed"]
    if weak_changes:
        return _Decision("flagged", tuple(weak_changes), "hours_may_have_changed")
    if open_:
        return _Decision("verified", tuple(open_))
    return _Decision("unconfirmed")


def _apply(lead: Evidence, support: tuple[Evidence, ...], dates: Sequence[date]) -> _Decision:
    """What the deciding evidence changes on the trip's dates."""
    status = lead.finding.status
    if status in CLOSED:
        return _Decision("closed", support, rows={d: () for d in dates})
    if status == "hours_changed":
        rows = {d: w for d in dates if (w := _windows_on(lead, d)) is not None}
        return _Decision("changed", support, rows=rows)
    if status == "open":
        return _Decision("verified", support)
    return _Decision("unconfirmed")


def _found(items: Sequence[Evidence], dates: Sequence[date]) -> _Decision | None:
    """Hours for a place that had none, if the evidence is strong enough; else None."""
    if any(e.finding.status in CLOSED and e.finding.confidence != "low" for e in items):
        return None
    solid = [e for e in items if e.finding.hours and e.finding.confidence != "low"]
    own = [e for e in solid if e.source_kind == "own_site" and e.finding.confidence == "high"]
    if own:
        support: tuple[Evidence, ...] = (own[0],)
    else:
        groups: dict[tuple[Windows | None, ...], list[Evidence]] = {}
        for e in solid:
            groups.setdefault(tuple(_windows_on(e, d) for d in dates), []).append(e)
        agreeing = [g for g in groups.values() if _independent(g)]
        if not agreeing:
            return None
        support = tuple(agreeing[0])
    keepable = next((e for e in support if e.source_kind != "places_api"), None)
    if keepable is not None:
        hours = keepable.finding.hours or []
        weekly = tuple(sorted((w.weekday, w.opens, w.closes) for w in hours))
        return _Decision("found", support, weekly=weekly)
    # Google Places only: for this trip's dates, not kept. A weekday it doesn't list is closed.
    return _Decision("found", support, rows={d: _windows_on(support[0], d) or () for d in dates})


def _windows_on(e: Evidence, d: date) -> Windows | None:
    """The windows a finding lists for `d`'s weekday; None when it doesn't list that weekday."""
    hours = [(w.opens, w.closes) for w in e.finding.hours or () if w.weekday == d.weekday()]
    return tuple(sorted(hours)) if hours else None


def _independent(items: Sequence[Evidence]) -> bool:
    return len({e.source_domain for e in items}) >= 2


def _hourless(conn: psycopg.Connection[Any], place_ids: set[str]) -> set[str]:
    """The places with no weekly hours from any source."""
    rows = conn.execute(
        "SELECT p.id::text FROM places p WHERE p.id = ANY(%s::uuid[])"
        " AND NOT EXISTS (SELECT 1 FROM opening_hours h WHERE h.place_id = p.id)",
        (list(place_ids),),
    ).fetchall()
    return {r[0] for r in rows}


def _known_places(conn: psycopg.Connection[Any], candidates: set[str]) -> set[str]:
    ids = [c for c in candidates if _is_uuid(c)]
    rows = conn.execute("SELECT id::text FROM places WHERE id = ANY(%s::uuid[])", (ids,)).fetchall()
    return {r[0] for r in rows}


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


def _log(conn: psycopg.Connection[Any], e: Evidence, *, applied: bool) -> str:
    row = conn.execute(
        "INSERT INTO verifications (place_id, source_url, source_domain, finding, confidence,"
        " evidence_quote, applied) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id::text",
        (
            e.place_id,
            e.source_url,
            e.source_domain,
            e.finding.status,
            e.finding.confidence,
            e.finding.evidence_quote,
            applied,
        ),
    ).fetchone()
    assert row is not None
    return str(row[0])


def _keep_hours(
    conn: psycopg.Connection[Any],
    place_id: str,
    weekly: Sequence[tuple[int, time, time]],
    logged: Sequence[tuple[str, Evidence]],
    applied: set[int],
) -> None:
    """The place's weekly hours, from the finding that decided them. OSM rows are never touched
    (there are none: this is only for places without hours)."""
    conn.execute(
        "DELETE FROM opening_hours WHERE place_id = %s AND source = 'verification'", (place_id,)
    )
    verification_id = next((vid for vid, e in logged if id(e) in applied), None)
    for weekday, opens, closes in weekly:
        conn.execute(
            "INSERT INTO opening_hours (place_id, weekday, opens, closes, crosses_midnight,"
            " source, verification_id) VALUES (%s, %s, %s, %s, %s, 'verification', %s)",
            (place_id, weekday, opens, closes, closes <= opens, verification_id),
        )


def _replace_exceptions(
    conn: psycopg.Connection[Any],
    place_id: str,
    dates: Sequence[date],
    rows: Mapping[date, Windows],
    logged: Sequence[tuple[str, Evidence]],
    applied: set[int],
) -> None:
    """The newest evidence supersedes earlier verification exceptions on these dates. OSM and
    manual exceptions are never touched."""
    conn.execute(
        "DELETE FROM opening_hours_exceptions WHERE place_id = %s AND source = 'verification'"
        " AND exception_date = ANY(%s::date[])",
        (place_id, list(dates)),
    )
    verification_id = next((vid for vid, e in logged if id(e) in applied), None)
    for day, windows in rows.items():
        spans: Sequence[tuple[time, time] | None] = windows or (None,)
        for span in spans:
            conn.execute(
                "INSERT INTO opening_hours_exceptions (place_id, exception_date, is_closed,"
                " opens, closes, crosses_midnight, source, verification_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, 'verification', %s)",
                (
                    place_id,
                    day,
                    span is None,
                    span[0] if span else None,
                    span[1] if span else None,
                    bool(span and span[1] <= span[0]),
                    verification_id,
                ),
            )
