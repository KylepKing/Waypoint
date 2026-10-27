"""The job queue's wiring, in memory: a job deferred by task name reaches the planning task."""

from typing import Any

import pytest
from procrastinate.testing import InMemoryConnector

from backend.jobs import tasks
from backend.jobs.app import PLAN_TRIP, TRIPS_QUEUE, app


async def test_the_worker_runs_a_job_deferred_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def run_trip(trip_id: str, planner: Any) -> None:
        seen.append(trip_id)

    monkeypatch.setattr(tasks, "run_trip", run_trip)
    monkeypatch.setattr(tasks, "_planner", lambda: None)
    with app.replace_connector(InMemoryConnector()) as in_memory:
        # By name, the way the API defers it without importing the tasks.
        await in_memory.configure_task(PLAN_TRIP).defer_async(trip_id="trip-1")
        await in_memory.run_worker_async(queues=[TRIPS_QUEUE], wait=False)
    assert seen == ["trip-1"]
