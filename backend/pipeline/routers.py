"""Helpers for scripts/add_city.sh.

    python -m backend.pipeline.routers add <graph> <url>   # register a walking router in .env
    python -m backend.pipeline.routers summary <slug>      # what a city has, after loading

A city whose extract isn't the main router's (OSRM_GRAPH) is routed by its own router, listed in
OSRM_ROUTERS as JSON {"graph": "base URL"} (backend/config.py). `add` merges one entry into .env,
keeping every other line as it is.
"""

import json
import sys
from pathlib import Path

ENV = Path(".env")
KEY = "OSRM_ROUTERS"


def add_router(graph: str, url: str, env: Path = ENV) -> dict[str, str]:
    """Set OSRM_ROUTERS[graph] = url in the env file; returns the routers it now lists."""
    lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
    routers: dict[str, str] = {}
    kept = []
    for line in lines:
        if line.startswith(f"{KEY}="):
            value = line.split("=", 1)[1].strip().strip("'\"")
            routers = json.loads(value) if value else {}
        else:
            kept.append(line)
    routers[graph] = url
    kept.append(f"{KEY}={json.dumps(routers)}")
    env.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return routers


def summary(slug: str) -> str:
    import psycopg

    from backend.db.session import sync_database_url

    with psycopg.connect(sync_database_url()) as conn:
        row = conn.execute(
            """
            SELECT c.name, c.snapshot_date, c.routing_graph, count(p.id),
                   count(p.id) FILTER (WHERE EXISTS (SELECT 1 FROM opening_hours h
                                                     WHERE h.place_id = p.id)),
                   count(p.id) FILTER (WHERE p.description_source = 'wikivoyage'),
                   count(p.id) FILTER (WHERE p.embedding IS NOT NULL)
            FROM cities c LEFT JOIN places p ON p.city_id = c.id
            WHERE c.slug = %s GROUP BY c.id
            """,
            (slug,),
        ).fetchone()
    if row is None:
        return f"{slug} is not loaded"
    name, snapshot, graph, places, hours, wikivoyage, embedded = row
    share = f"{100 * hours / places:.0f}%" if places else "-"
    return (
        f"{name} (snapshot {snapshot}, walking graph {graph or 'none'}): {places} places,"
        f" {hours} with opening hours ({share}), {wikivoyage} with Wikivoyage descriptions,"
        f" {embedded} embedded"
    )


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[0] == "add":
        print(f"{KEY} = {json.dumps(add_router(args[1], args[2]))}")
        return 0
    if len(args) == 2 and args[0] == "summary":
        print(summary(args[1]))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
