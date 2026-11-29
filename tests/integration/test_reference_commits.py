"""The evaluation runner's checker connection writes the walking times it fills in at once. A run
holds two connections (the planner's and the checker's): rows left uncommitted stayed locked, and
the planner waited on them forever when a later case needed the same pairs."""

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest

from eval.reference import DbReference
from eval.run_eval import reference_connection
from tests.integration.test_checker_db import add_city, add_place

INSERT = "INSERT INTO travel_times (origin_id, dest_id, mode, seconds) VALUES (%s, %s, 'walk', 60)"


@pytest.fixture
def two_places(database_url: str) -> Iterator[list[Any]]:
    with psycopg.connect(database_url, autocommit=True) as db:
        with db.cursor() as cur:
            city = add_city(cur, "lockville")
            ids = [add_place(cur, city, "A"), add_place(cur, city, "B")]
        yield ids
        db.execute("DELETE FROM travel_times WHERE origin_id = ANY(%s)", (ids,))
        db.execute("DELETE FROM places WHERE id = ANY(%s)", (ids,))
        db.execute("DELETE FROM cities WHERE slug = 'lockville'")


def test_the_checkers_walking_times_never_hold_locks(
    database_url: str, two_places: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = two_places

    def fill(conn: psycopg.Connection[Any], ids: Any, *_: Any) -> None:
        conn.execute(
            INSERT,
            (a, b),
        )

    monkeypatch.setattr("backend.pipeline.matrix.ensure_walking_times", fill)
    with reference_connection() as checker, psycopg.connect(database_url) as planner:
        DbReference(checker).prefetch([a, b], "walk")
        planner.execute("SET lock_timeout = '2s'")  # waits on an uncommitted row would fail here
        planner.execute(
            INSERT
            + " ON CONFLICT (origin_id, dest_id, mode) DO UPDATE SET seconds = EXCLUDED.seconds",
            (a, b),
        )
        planner.commit()
