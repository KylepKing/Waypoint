"""A multi-city trip planned one job per leg (decision 13): the trip's job prepares the legs and
queues a job for each; each leg's job plans its city and saves its days; the last to finish
queues the join, which explains the trip and marks it done. A leg whose job fails still counts,
so the trip finishes with the rest."""

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from procrastinate.testing import InMemoryConnector

from backend.jobs.app import FINISH_TRIP, PLAN_LEG, app
from backend.jobs.tasks import run_finish, run_leg_job, run_trip
from tests.harness.fake_llm import FakeLLM, as_json, text
from tests.integration.test_jobs import planner, queue, trip
from tests.integration.test_multi_city import PARSED, leg_script, two_cities  # noqa: F401

REQUEST = "A night in Lakeside then a night in Hillside from June 4, two of us, $400"


@pytest.fixture
def jobs() -> Iterator[InMemoryConnector]:
    connector = InMemoryConnector()
    with app.replace_connector(connector):
        yield connector


def queued(jobs: InMemoryConnector, task: str) -> list[dict[str, Any]]:
    return [j["args"] for j in jobs.jobs.values() if j["task_name"] == task]


def legs(conn: psycopg.Connection[Any], trip_id: str) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT sequence, status, mode FROM trip_legs WHERE trip_id = %s ORDER BY sequence",
        (trip_id,),
    ).fetchall()


async def test_each_city_is_its_own_job_and_the_last_one_joins_the_trip(
    conn: psycopg.Connection[Any],
    two_cities: dict[str, str],  # noqa: F811
    jobs: InMemoryConnector,
) -> None:
    trip_id = queue(conn, REQUEST)
    await run_trip(trip_id, planner(conn, FakeLLM([as_json(PARSED)]), fan_out=True))
    assert queued(jobs, PLAN_LEG) == [
        {"trip_id": trip_id, "sequence": 1},
        {"trip_id": trip_id, "sequence": 2},
    ]
    assert trip(conn, trip_id)["status"] == "running"
    assert legs(conn, trip_id) == [(1, "pending", "full"), (2, "pending", "full")]

    # The legs can finish in any order; the second to finish queues the join.
    await run_leg_job(trip_id, 2, planner(conn, FakeLLM(leg_script()), fan_out=True))
    assert queued(jobs, FINISH_TRIP) == []
    await run_leg_job(trip_id, 1, planner(conn, FakeLLM(leg_script()), fan_out=True))
    assert queued(jobs, FINISH_TRIP) == [{"trip_id": trip_id}]
    assert [s for _, s, _ in legs(conn, trip_id)] == ["done", "done"]

    await run_finish(trip_id, planner(conn, FakeLLM([text("Lakeside, then Hillside.")])))
    done = trip(conn, trip_id)
    assert (done["status"], done["outcome"], done["mode"]) == ("done", "planned", "full")
    assert done["explanation"] == "Lakeside, then Hillside."
    days = conn.execute(
        "SELECT day_date, leg_sequence, hotel_place_id::text FROM trip_days WHERE trip_id = %s"
        " ORDER BY day_date",
        (trip_id,),
    ).fetchall()
    assert [(seq, hotel) for _, seq, hotel in days] == [
        (1, two_cities["Lakeside Inn"]),
        (2, two_cities["Hill Lodge"]),
    ]
    events = [
        r[0]
        for r in conn.execute(
            "SELECT payload->>'detail' FROM trip_events WHERE trip_id = %s ORDER BY seq",
            (trip_id,),
        )
    ]
    assert "planning 2 cities at once" in events
    assert any(e.startswith("Hillside: ") for e in events)


async def test_a_failed_city_job_still_lets_the_trip_finish(
    conn: psycopg.Connection[Any],
    two_cities: dict[str, str],  # noqa: F811
    jobs: InMemoryConnector,
) -> None:
    def broken(_conn: Any) -> Any:
        def ensure(ids: Any) -> None:
            raise RuntimeError("router exploded")

        return ensure

    trip_id = queue(conn, REQUEST)
    await run_trip(trip_id, planner(conn, FakeLLM([as_json(PARSED)]), fan_out=True))
    await run_leg_job(trip_id, 1, planner(conn, FakeLLM(leg_script()), fan_out=True))
    await run_leg_job(
        trip_id,
        2,
        planner(conn, FakeLLM(leg_script()), fan_out=True, ensure_travel_times=broken),
    )
    assert legs(conn, trip_id) == [(1, "done", "full"), (2, "failed", "basic")]
    await run_finish(trip_id, planner(conn, FakeLLM([text("Lakeside; Hillside fell through.")])))
    done = trip(conn, trip_id)
    assert (done["status"], done["outcome"], done["mode"]) == ("done", "planned", "degraded")
