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
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import psycopg

from backend.breaker import CircuitBreaker
from backend.config import get_settings
from backend.db.session import sync_database_url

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


def router_url(graph: str | None) -> str | None:
    """The OSRM base URL that serves this walking graph, or None if no router does."""
    if graph is None:
        return None
    settings = get_settings()
    if graph in settings.osrm_routers:
        return settings.osrm_routers[graph]
    if graph == settings.osrm_graph:
        return settings.osrm_url
    service = settings.router_service_url
    if service and service_graphs(service).get(graph) == "ready":
        return f"{service.rstrip('/')}/{graph}"
    return None


SERVICE_TTL_SECONDS = 30
_service_cache: dict[str, tuple[float, dict[str, str]]] = {}


def service_graphs(service: str) -> dict[str, str]:
    """{graph: status} from the router service, cached briefly. Empty if it's unreachable: places
    then get estimated walking times, as when any router is down."""
    now = time.monotonic()
    cached = _service_cache.get(service)
    if cached and now - cached[0] < SERVICE_TTL_SECONDS:
        return cached[1]
    try:
        response = httpx.get(f"{service.rstrip('/')}/graphs", timeout=3)
        response.raise_for_status()
        graphs = {name: str(g.get("status")) for name, g in response.json().items()}
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        logger.warning("router service unavailable: %s", exc)
        graphs = {}
    _service_cache[service] = (now, graphs)
    return graphs


def forget_service_graphs() -> None:
    _service_cache.clear()


def ensure_walking_times(
    conn: psycopg.Connection[Any],
    place_ids: Sequence[uuid.UUID | str],
    breakers: Mapping[str, CircuitBreaker] | None = None,
) -> int:
    """Store walking times between every pair of these places that share a walking graph (their
    cities' routing_graph). Returns the number of pairs added.

    Each graph's places go to the router for that graph only; pairs across graphs (different
    regions, as a multi-city trip would have) are not walks and are left out. Places in a city
    with no graph at all (built on demand, decision 8) are skipped: their walking times are
    estimated by the caller, by design, and never stored. Ids may be UUIDs or their strings; ids
    with no matching place are ignored. After storing what it could, raises OsrmUnavailable if a
    graph has no router, its router failed, or its breaker (`breakers`, keyed by graph) is
    open."""
    ids = list(dict.fromkeys(uuid.UUID(str(pid)) for pid in place_ids))
    if len(ids) < 2:
        return 0
    added, problems = 0, []
    with conn.cursor() as cur:
        rows = cur.execute(
            "SELECT p.id, ST_X(p.location::geometry), ST_Y(p.location::geometry), c.routing_graph,"
            " c.slug FROM places p JOIN cities c ON c.id = p.city_id WHERE p.id = ANY(%s)",
            (ids,),
        ).fetchall()
        order = {pid: i for i, pid in enumerate(ids)}
        groups: dict[str | None, list[tuple[uuid.UUID, Point, str]]] = {}
        for pid, lon, lat, graph, slug in sorted(rows, key=lambda r: order[r[0]]):
            groups.setdefault(graph, []).append((pid, (lon, lat), slug))
        for graph, members in groups.items():
            if graph is None or len(members) < 2:
                continue
            if _all_stored(cur, [pid for pid, _, _ in members]):
                continue
            url = router_url(graph)
            if url is None:
                cities = ", ".join(sorted({slug for _, _, slug in members}))
                problems.append(f"no walking router for {graph} ({cities})")
                continue
            breaker = None if breakers is None else breakers[graph]
            try:
                durations = _fetch(url, breaker, [point for _, point, _ in members])
            except OsrmUnavailable as exc:
                problems.append(str(exc))
                continue
            added += _store(cur, [pid for pid, _, _ in members], durations)
    if problems:
        raise OsrmUnavailable("; ".join(problems))
    return added


def _all_stored(cur: psycopg.Cursor[Any], ids: list[uuid.UUID]) -> bool:
    have = cur.execute(
        "SELECT count(*) FROM travel_times WHERE mode = 'walk'"
        " AND origin_id = ANY(%(ids)s) AND dest_id = ANY(%(ids)s)",
        {"ids": ids},
    ).fetchone()
    return have is not None and have[0] == len(ids) * (len(ids) - 1)


def _store(
    cur: psycopg.Cursor[Any], ids: list[uuid.UUID], durations: list[list[float | None]]
) -> int:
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


def _fetch(
    url: str, breaker: CircuitBreaker | None, points: list[Point]
) -> list[list[float | None]]:
    if breaker is not None and not breaker.allow():
        raise OsrmUnavailable("OSRM failing; skipped while its circuit breaker is open")
    settings = get_settings()
    try:
        with httpx.Client(base_url=url, timeout=settings.osrm_timeout_seconds) as c:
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
    parser.add_argument("city", help="a city slug (backend/pipeline/cities.py)")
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
