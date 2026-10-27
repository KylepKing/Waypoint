"""A trip's progress as server-sent events (spec: "Progress events").

The worker writes each stage to trip_events and NOTIFYs the trip id (backend/jobs/store.py). Each
stream holds one LISTEN connection and, on every notification or heartbeat, sends the events past
the last sequence number it sent. So a client resuming with Last-Event-ID first gets what it
missed, then the rest live, and no event is sent twice. Once the trip is done or failed the stream
sends a final `end` event (no id: it is not a stored event) and closes.

Wire format, one block per event:

    id: 3
    event: solved
    data: {"seq": 3, "type": "solved", "detail": "optimal via routing", "at": "..."}
"""

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import psycopg

from backend.db.session import sync_database_url
from backend.jobs.app import EVENTS_CHANNEL

HEARTBEAT_SECONDS = 15.0  # an SSE comment this often keeps proxies from closing an idle stream
RETRY_MS = 3000  # how long a disconnected browser waits before reconnecting


async def stream(
    trip_id: uuid.UUID, after: int, *, heartbeat_seconds: float = HEARTBEAT_SECONDS
) -> AsyncIterator[str]:
    async with await psycopg.AsyncConnection.connect(sync_database_url(), autocommit=True) as conn:
        # Listen before the first read, so nothing written in between is missed. psycopg keeps
        # notifications that arrive while a query runs and hands them to the next notifies().
        await conn.execute(f"LISTEN {EVENTS_CHANNEL}")
        yield f"retry: {RETRY_MS}\n\n"
        while True:
            cur = await conn.execute(
                "SELECT seq, event_type, payload, created_at FROM trip_events"
                " WHERE trip_id = %s AND seq > %s ORDER BY seq",
                (trip_id, after),
            )
            for seq, kind, payload, at in await cur.fetchall():
                yield _event(kind, {"seq": seq, "type": kind, **payload, "at": at.isoformat()}, seq)
                after = seq
            cur = await conn.execute(
                "SELECT status, outcome, mode FROM trips WHERE id = %s", (trip_id,)
            )
            row = await cur.fetchone()
            if row is None:  # deleted mid-stream
                yield _event("end", {"status": "gone", "outcome": None, "mode": None})
                return
            if row[0] in ("done", "failed"):
                yield _event("end", {"status": row[0], "outcome": row[1], "mode": row[2]})
                return
            heard = False
            async for notice in conn.notifies(timeout=heartbeat_seconds):
                if notice.payload == str(trip_id):
                    heard = True
                    break
            if not heard:
                yield ": keepalive\n\n"


def _event(kind: str, data: dict[str, Any], seq: int | None = None) -> str:
    head = "" if seq is None else f"id: {seq}\n"
    return f"{head}event: {kind}\ndata: {json.dumps(data)}\n\n"
