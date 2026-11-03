"""Fallback rate by stage (spec: degradation and fallback): how often each rung of the ladder was
taken, over the trips the worker finished.

    python -m eval.fallback_rate                  # every finished trip
    python -m eval.fallback_rate --since 2031-06-01

Reads trips.fallbacks, which the harness fills with each stage that fell back (agent, retrieval,
relaxed, routing, travel_times, database, explanation, basic); a stage counts once per trip. Also
reports the share of trips by mode and the share that failed outright. Clarifying questions and
unsupported cities are left out: they end before any stage could fall back.
"""

import argparse
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any


@dataclass(frozen=True)
class FinishedTrip:
    status: str  # done | failed
    mode: str  # full | degraded | basic
    fallbacks: tuple[str, ...]


@dataclass(frozen=True)
class FallbackReport:
    trips: int
    failed: int
    by_mode: dict[str, int]
    by_stage: dict[str, int]

    def rate(self, count: int) -> float:
        return count / self.trips if self.trips else 0.0


def report(trips: Sequence[FinishedTrip]) -> FallbackReport:
    stages: Counter[str] = Counter()
    for trip in trips:
        stages.update(set(trip.fallbacks))
    done = [t for t in trips if t.status == "done"]
    return FallbackReport(
        trips=len(trips),
        failed=len(trips) - len(done),
        by_mode=dict(Counter(t.mode for t in done)),
        by_stage=dict(stages.most_common()),
    )


def table(r: FallbackReport) -> str:
    lines = ["| | Trips | Rate |", "|---|---|---|"]
    for mode in ("full", "degraded", "basic"):
        n = r.by_mode.get(mode, 0)
        lines.append(f"| mode {mode} | {n} | {r.rate(n):.0%} |")
    lines.append(f"| failed | {r.failed} | {r.rate(r.failed):.0%} |")
    for stage, n in r.by_stage.items():
        lines.append(f"| fell back: {stage} | {n} | {r.rate(n):.0%} |")
    lines.append(f"| **total** | **{r.trips}** | |")
    return "\n".join(lines)


def load(conn: Any, since: date | None) -> list[FinishedTrip]:
    rows = conn.execute(
        "SELECT status, mode, fallbacks FROM trips"
        " WHERE (status = 'failed' OR outcome IN ('planned', 'infeasible'))"
        " AND (%(since)s::date IS NULL OR created_at >= %(since)s::date)",
        {"since": since},
    ).fetchall()
    return [FinishedTrip(status, mode, tuple(fallbacks)) for status, mode, fallbacks in rows]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--since", type=date.fromisoformat, help="only trips created from then")
    args = parser.parse_args(argv)

    import psycopg

    from backend.db.session import sync_database_url

    with psycopg.connect(sync_database_url()) as conn:
        trips = load(conn, args.since)
    if not trips:
        print("no finished trips")
        return 0
    print(table(report(trips)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
