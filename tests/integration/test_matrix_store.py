"""ensure_walking_times against real Postgres, with OSRM replaced by a fake."""

from typing import Any

import psycopg
import pytest

from backend.pipeline import matrix


def test_stores_every_pair_once_and_skips_cached_sets(
    conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fake_fetch(client: object, points: list[tuple[float, float]]) -> list[list[float | None]]:
        calls.append(len(points))
        return [
            [0.0 if i == j else 60.4 * (i + j) for j in range(len(points))]
            for i in range(len(points))
        ]

    monkeypatch.setattr(matrix, "fetch_durations", fake_fetch)
    with conn.cursor() as cur:
        city = cur.execute(
            "INSERT INTO cities (slug, name, country, timezone, snapshot_date)"
            " VALUES ('t', 'T', 'US', 'America/Chicago', '2026-10-13') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        ids = [
            cur.execute(
                "INSERT INTO places (city_id, osm_id, name, category, location)"
                " VALUES (%s, %s, 'p', 'attraction', %s) RETURNING id",
                (city, f"node/{i}", f"SRID=4326;POINT(-90.0{i} 29.95)"),
            ).fetchone()[0]  # type: ignore[index]
            for i in range(3)
        ]

    assert matrix.ensure_walking_times(conn, [str(i) for i in ids]) == 6  # string ids work too
    assert matrix.ensure_walking_times(conn, ids) == 0  # all cached: OSRM not called again
    assert calls == [3]
    assert matrix.ensure_walking_times(conn, [ids[0], "00000000-0000-0000-0000-000000000000"]) == 0
    assert calls == [3]  # one real place is not a pair: OSRM never sees an empty request
    seconds = conn.execute(
        "SELECT seconds FROM travel_times WHERE origin_id = %s AND dest_id = %s", (ids[0], ids[1])
    ).fetchone()
    assert seconds == (60,)
