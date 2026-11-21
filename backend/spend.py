"""Recording spend that doesn't belong to a trip (decision 12, part 3): evaluation runs and the
model's description rewrites in city builds. Trips record theirs in llm_calls."""

import json
from typing import Any

import psycopg

Purpose = str  # "evaluation" | "build"


def record(
    conn: psycopg.Connection[Any],
    *,
    service: str,
    purpose: Purpose,
    cost_usd: float,
    detail: dict[str, Any] | None = None,
) -> None:
    """One paid amount. Zero amounts aren't recorded."""
    if cost_usd <= 0:
        return
    conn.execute(
        "INSERT INTO spend_log (service, purpose, cost_usd, detail) VALUES (%s, %s, %s, %s)",
        (service, purpose, cost_usd, json.dumps(detail or {})),
    )
