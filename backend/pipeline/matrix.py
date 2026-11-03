"""Walking times between places, from OSRM's /table endpoint, cached in travel_times.

    python -m backend.pipeline.matrix new-orleans --category attraction --limit 40

travel_times grows as n^2, so the spec says to fill it only for a request's candidate subset and
cache the result, not for the whole city. `ensure_walking_times` is that entry point; Phase 5/7 call
it per request, and the CLI exists to exercise it. Pairs already stored are not requested again.

OSRM caps how many coordinates one /table call may carry (OSRM_MAX_TABLE_SIZE, set on osrm-routed),
so larger sets are split into tiles of sources x destinations that each fit under the cap.
"""

import argparse
import logging
import uuid
from collections.abc import Sequence
from typing import Any

import httpx
import psycopg

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.pipeline.cities import CITIES

logger = logging.getLogger(__name__)

Point = tuple[float, float]  # lon, lat: OSRM's order


class OsrmUnavailable(RuntimeError):
    """OSRM failed or timed out, or is being skipped while its circuit breaker is open."""


def tiles(n: int, max_coordinates: int) -> list[tuple[range, range]]:
    """(sources, destinations) index ranges covering an n x n matrix, each within the cap."""
    if n <= max_coordinates:
        return [(range(n), range(n))]
    step = max_coordinates // 2
    blocks = [range(i, min(i + step, n)) for i in range(0, n, step)]
    return [(src, dst) for src in blocks for dst in blocks]


def fetch_durations(client: httpx.Client, points: Sequence[Point]) -> list[list[float | None]]:
    """Walking seconds from every point to every other. None where OSRM finds no route."""
    settings = get_settings()
    n = len(points)
    matrix: list[list[float | None]] = [[None] * n for _ in range(n)]
    for sources, destinations in tiles(n, settings.osrm_max_table_size):
        if len(sources) == n and len(destinations) == n:
            coords, params = list(points), {"annotations": "duration"}
        else:
            coords = [points[i] for i in sources] + [points[j] for j in destinations]
            params = {
                "annotations": "duration",
                "sources": ";".join(str(k) for k in range(len(sources))),
                "destinations": ";".join(str(len(sources) + k) for k in range(len(destinations))),
            }
        path = ";".join(f"{lon:.6f},{lat:.6f}" for lon, lat in coords)
        response = client.get(f"/table/v1/{settings.osrm_profile}/{path}", params=params)
        response.raise_for_status()
        body = response.json()
        if body.get("code") != "Ok":
            raise OsrmUnavailable(f"OSRM table failed: {body.get('code')} {body.get('message')}")
        for a, i in enumerate(sources):
            for b, j in enumerate(destinations):
                matrix[i][j] = body["durations"][a][b]
    return matrix


def ensure_walking_times(
    conn: psycopg.Connection[Any],
    place_ids: Sequence[uuid.UUID | str],
    breaker: CircuitBreaker | None = None,
) -> int:
    """Store walking times between every pair of these places. Returns the number of pairs added.

    Ids may be UUIDs or their strings. Ids with no matching place are ignored. Raises
    OsrmUnavailable when OSRM fails, and at once while `breaker` (if given) is open."""
    ids = list(dict.fromkeys(uuid.UUID(str(pid)) for pid in place_ids))
    if len(ids) < 2:
        return 0
    with conn.cursor() as cur:
        have = cur.execute(
            "SELECT count(*) FROM travel_times WHERE mode = 'walk'"
            " AND origin_id = ANY(%(ids)s) AND dest_id = ANY(%(ids)s)",
            {"ids": ids},
        ).fetchone()
        if have is not None and have[0] == len(ids) * (len(ids) - 1):
            return 0
        rows = cur.execute(
            "SELECT id, ST_X(location::geometry), ST_Y(location::geometry) FROM places"
            " WHERE id = ANY(%s)",
            (ids,),
        ).fetchall()
        located = {pid: (lon, lat) for pid, lon, lat in rows}
        ids = [pid for pid in ids if pid in located]
        if len(ids) < 2:
            return 0

        durations = _fetch(breaker, [located[pid] for pid in ids])

        pairs = [
            (ids[i], ids[j], round(seconds))
            for i, row in enumerate(durations)
            for j, seconds in enumerate(row)
            if i != j and seconds is not None
        ]
        cur.executemany(
            "INSERT INTO travel_times (origin_id, dest_id, mode, seconds)"
            " VALUES (%s, %s, 'walk', %s)"
            " ON CONFLICT (origin_id, dest_id, mode) DO UPDATE SET seconds = EXCLUDED.seconds",
            pairs,
        )
    unroutable = len(ids) * (len(ids) - 1) - len(pairs)
    if unroutable:
        logger.warning("%d pairs have no walking route", unroutable)
    return len(pairs)


def _fetch(breaker: CircuitBreaker | None, points: list[Point]) -> list[list[float | None]]:
    if breaker is not None and not breaker.allow():
        raise OsrmUnavailable("OSRM failing; skipped while its circuit breaker is open")
    settings = get_settings()
    try:
        with httpx.Client(base_url=settings.osrm_url, timeout=settings.osrm_timeout_seconds) as c:
            durations = fetch_durations(c, points)
    except (httpx.HTTPError, OsrmUnavailable) as exc:
        if breaker is not None:
            breaker.failed()
        if isinstance(exc, OsrmUnavailable):
            raise
        raise OsrmUnavailable(f"OSRM request failed: {type(exc).__name__}: {exc}") from exc
    if breaker is not None:
        breaker.succeeded()
    return durations


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("city", choices=sorted(CITIES))
    parser.add_argument("--category", choices=["attraction", "restaurant", "venue", "hotel"])
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    with psycopg.connect(sync_database_url()) as conn:
        ids = [
            row[0]
            for row in conn.execute(
                "SELECT p.id FROM places p JOIN cities c ON c.id = p.city_id"
                " WHERE c.slug = %s AND (%s::text IS NULL OR p.category = %s)"
                " ORDER BY p.name LIMIT %s",
                (args.city, args.category, args.category, args.limit),
            ).fetchall()
        ]
        added = ensure_walking_times(conn, ids)
        stats = conn.execute(
            "SELECT count(*), round(avg(seconds) / 60.0, 1), round(max(seconds) / 60.0, 1)"
            " FROM travel_times WHERE mode = 'walk'"
            " AND origin_id = ANY(%(ids)s) AND dest_id = ANY(%(ids)s)",
            {"ids": ids},
        ).fetchone()
    logger.info(
        "%d places: %d pairs added; stored %s (pairs, mean min, max min)", len(ids), added, stats
    )


if __name__ == "__main__":
    main()
