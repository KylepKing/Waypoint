"""Dev portal operations (decision 12, part 6): health, recent trips, evaluation runs, and builds
left running by a builder that stopped."""

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import psycopg
import pyotp
import pytest
from procrastinate.testing import InMemoryConnector

from backend.api import ops
from backend.api.builds import INTERRUPTED
from backend.jobs.app import defer_app as jobs
from tests.integration.test_auth import EMAIL, PASSWORD, client  # noqa: F401  (fixture)

Client = tuple[httpx.AsyncClient, str]


async def sign_in(signed: Client) -> dict[str, str]:
    http, secret = signed
    code = pyotp.TOTP(secret).now()
    await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})
    return {"X-CSRF-Token": http.cookies["waypoint_csrf"]}


@pytest.fixture
def queue() -> Iterator[InMemoryConnector]:
    connector = InMemoryConnector()
    with jobs.replace_connector(connector):
        yield connector


async def test_a_build_whose_builder_stopped_is_failed_and_can_be_retried(
    client: Client,  # noqa: F811
    database_url: str,
    queue: InMemoryConnector,
) -> None:
    with psycopg.connect(database_url, autocommit=True) as db:
        job = db.execute(
            "INSERT INTO build_jobs (mode, created_at)"
            " VALUES ('on_demand', now() - interval '1 hour')"
            " RETURNING id"
        ).fetchone()
        assert job is not None
        city = db.execute(
            "INSERT INTO build_job_cities (job_id, geonames_id, name, country, status, stage)"
            " VALUES (%s, 21, 'Stuckton', 'PT', 'running', 'places') RETURNING id",
            (job[0],),
        ).fetchone()
        assert city is not None
    try:
        headers = await sign_in(client)
        http = client[0]
        # No queue job holds it, so its builder is gone: failed, with a reason, retryable.
        listed = (await http.get("/admin/builds")).json()
        stuck = listed[0]["cities"][0]
        assert stuck["status"] == "failed" and stuck["error"] == INTERRUPTED

        url = f"/admin/builds/cities/{city[0]}/retry"
        retried = await http.post(url, headers=headers)
        assert retried.status_code == 200
        assert retried.json()["cities"][0]["status"] == "queued"
        assert len(queue.jobs) == 1
        assert (await http.post(url, headers=headers)).status_code == 409  # only from failed
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM build_jobs")


async def test_recent_trips_show_cost_fallbacks_and_a_stuck_trip(
    client: Client,  # noqa: F811
    database_url: str,
) -> None:
    with psycopg.connect(database_url, autocommit=True) as db:
        trip = db.execute(
            "INSERT INTO trips (raw_request, status) VALUES ('3 days in Lisbon', 'running')"
            " RETURNING id"
        ).fetchone()
        assert trip is not None
        db.execute(
            "INSERT INTO trip_events (trip_id, seq, event_type, payload, created_at) VALUES"
            " (%(t)s, 1, 'parsed', '{}', now() - interval '40 seconds'),"
            " (%(t)s, 2, 'degraded', '{\"detail\": \"hours unchecked\"}', now())",
            {"t": trip[0]},
        )
        db.execute(
            "INSERT INTO llm_calls (trip_id, purpose, model, prompt_tokens, completion_tokens,"
            " cached_tokens, cost_usd, seconds) VALUES (%s, 'parse', 'm', 10, 5, 0, 0.0125, 1.5)",
            (trip[0],),
        )
    try:
        await sign_in(client)
        http = client[0]
        rows = (await http.get("/admin/trips")).json()
        row = next(r for r in rows if r["id"] == str(trip[0]))
        assert row["cost_usd"] == pytest.approx(0.0125)
        assert row["fallbacks"] == ["hours unchecked"]
        assert row["seconds"] == 40
        assert row["stuck"] is True  # running, but no worker holds its job

        detail = (await http.get(f"/admin/trips/{trip[0]}")).json()
        assert [s["stage"] for s in detail["stages"]] == ["parsed", "degraded"]
        assert detail["calls"][0]["purpose"] == "parse"
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            # Model calls outlive their trip (the link is set to null), so remove them first.
            db.execute("DELETE FROM llm_calls WHERE trip_id = %s", (trip[0],))
            db.execute("DELETE FROM trips WHERE id = %s", (trip[0],))


async def test_health_says_when_no_worker_is_running(
    client: Client,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "_service_checks", lambda: [])  # no network in tests
    monkeypatch.setattr(ops, "_health", None)
    await sign_in(client)
    health = (await client[0].get("/admin/health")).json()
    checks = {c["name"]: c for c in health["checks"]}
    assert checks["Database"]["state"] == "ok"
    assert checks["Job queue"]["state"] == "down"
    assert [q["name"] for q in health["queues"]] == ["builds", "trips"]


async def test_evaluation_runs_and_their_reports(
    client: Client,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run = tmp_path / "first-run"
    run.mkdir()
    summary = [{"arm": "waypoint", "cases": 3, "pass_rate": 0.67, "total_cost_usd": 0.4}]
    (run / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run / "report.html").write_text("<h1>charts</h1>", encoding="utf-8")
    monkeypatch.setattr(ops, "EVAL_RESULTS", tmp_path)
    await sign_in(client)
    http = client[0]

    runs = (await http.get("/admin/evals")).json()
    assert runs[0]["name"] == "first-run" and runs[0]["has_report"] is True
    assert runs[0]["arms"][0]["pass_rate"] == 0.67
    report = await http.get("/admin/evals/first-run/report")
    assert report.status_code == 200 and "charts" in report.text
    assert (await http.get("/admin/evals/..%2Ffirst-run/report")).status_code == 404
