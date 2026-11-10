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


def test_recording_llm_records_each_call_once_across_threads() -> None:
    """Verification calls the model from several threads on one ledger."""
    import threading

    from backend.jobs.tasks import RecordingLLM
    from backend.llm.gateway import Ledger
    from tests.harness.fake_llm import FakeLLM, text

    recorded: list[object] = []
    llm = RecordingLLM(FakeLLM([text("ok")] * 40), recorded.append)
    ledger = Ledger()
    barrier = threading.Barrier(8)

    def call() -> None:
        barrier.wait()
        for _ in range(5):
            llm.chat(ledger=ledger, model="m", messages=[], purpose="extract")

    threads = [threading.Thread(target=call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ledger.calls) == 40
    assert len(recorded) == 40 and len({id(c) for c in recorded}) == 40
