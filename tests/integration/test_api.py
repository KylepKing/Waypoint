"""The trip API against a real database: queueing with idempotency, reading a trip back, and the
progress stream, live and resumed. The job queue is Procrastinate's in-memory one; a planning job is
run directly with a scripted model, so there are no real model calls."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import date
from typing import Any

import httpx
import psycopg
import pytest
from procrastinate.testing import InMemoryConnector

from backend.api import events
from backend.api.main import app
from backend.db.session import get_engine, get_sessionmaker
from backend.harness.constraints import TripConstraints
from backend.harness.orchestrator import TripOutcome
from backend.jobs import store
from backend.jobs.app import EVENTS_CHANNEL, PLAN_TRIP, TRIPS_QUEUE
from backend.jobs.app import defer_app as jobs
from backend.jobs.tasks import Planner, run_trip
from backend.llm.gateway import Ledger
from tests.harness.fake_llm import FakeLLM
from tests.integration.test_jobs import PLANNED
from tests.integration.test_orchestrator import REQUEST
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import make_lakeside, straight_line_times


@pytest.fixture
def queue() -> Iterator[InMemoryConnector]:
    connector = InMemoryConnector()
    with jobs.replace_connector(connector):
        yield connector


@pytest.fixture
async def client(database_url: str, queue: InMemoryConnector) -> AsyncIterator[httpx.AsyncClient]:
    # The API commits through its own connections, so this test's rows are deleted afterwards.
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await get_engine().dispose()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("DELETE FROM trips")
        db.execute("DELETE FROM llm_calls")
        db.execute("DELETE FROM map_usage")


@pytest.fixture
def lakeside(database_url: str) -> Iterator[dict[str, str]]:
    """The invented city, committed so the API's connections can see it."""
    with psycopg.connect(database_url, autocommit=True) as db:
        with db.transaction():
            ids = make_lakeside(db)
        yield ids
        db.execute("DELETE FROM trips")
        db.execute(
            "DELETE FROM places WHERE city_id = (SELECT id FROM cities WHERE slug = 'lakeside')"
        )
        db.execute("DELETE FROM cities WHERE slug = 'lakeside'")


def planner(database_url: str) -> Planner:
    return Planner(
        status_connection=lambda: psycopg.connect(database_url, autocommit=True),
        work_connection=lambda: psycopg.connect(database_url),
        llm=FakeLLM(list(PLANNED)),
        embedder=TopicEmbedder(),
        ensure_travel_times=straight_line_times,
        trip_budget_usd=1.0,
        monthly_budget_usd=100.0,
        timeout_seconds=300.0,
        today=lambda: date(2031, 6, 1),
    )


def parse_sse(body: str) -> list[dict[str, Any]]:
    """The stream's events as {id, event, data}; comments and the retry hint are left out."""
    parsed = []
    for block in body.split("\n\n"):
        fields = dict(
            line.split(": ", 1) for line in block.splitlines() if line and not line.startswith(":")
        )
        if "event" in fields:
            parsed.append(
                {
                    "id": int(fields["id"]) if "id" in fields else None,
                    "event": fields["event"],
                    "data": json.loads(fields["data"]),
                }
            )
    return parsed


async def submit(client: httpx.AsyncClient, request: str = REQUEST, **headers: str) -> Any:
    return await client.post("/trips", json={"request": request}, headers=headers)


# --- POST /trips ---------------------------------------------------------------------------------


async def test_post_queues_a_trip_and_its_job(
    client: httpx.AsyncClient, queue: InMemoryConnector
) -> None:
    response = await submit(client)
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"
    (job,) = queue.jobs.values()
    assert (job["task_name"], job["queue_name"], job["args"]) == (
        PLAN_TRIP,
        TRIPS_QUEUE,
        {"trip_id": body["trip_id"]},
    )


async def test_the_same_request_twice_is_one_trip(
    client: httpx.AsyncClient, queue: InMemoryConnector
) -> None:
    first = await submit(client)
    again = await submit(
        client,
        "  two days in LAKESIDE from june 4, jazz and history, good food, and blue note cellar ",
    )
    assert first.status_code == 202 and again.status_code == 200
    assert again.json()["trip_id"] == first.json()["trip_id"]
    assert len(queue.jobs) == 1


async def test_idempotency_key(client: httpx.AsyncClient, queue: InMemoryConnector) -> None:
    first = await submit(client, **{"Idempotency-Key": "abc"})
    repeat = await submit(client, **{"Idempotency-Key": "abc"})
    assert repeat.status_code == 200 and repeat.json()["trip_id"] == first.json()["trip_id"]
    clash = await submit(client, "a different trip", **{"Idempotency-Key": "abc"})
    assert clash.status_code == 409
    # Another key is another trip, even for the same words.
    other = await submit(client, **{"Idempotency-Key": "xyz"})
    assert other.status_code == 202 and other.json()["trip_id"] != first.json()["trip_id"]
    assert len(queue.jobs) == 2


async def test_queue_down_leaves_no_trip_behind(
    client: httpx.AsyncClient, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Down:
        async def defer_async(self, **kwargs: Any) -> int:
            raise ConnectionError("queue unreachable")

    monkeypatch.setattr(jobs, "configure_task", lambda name: Down())
    response = await submit(client)
    assert response.status_code == 503
    with psycopg.connect(database_url) as db:
        assert db.execute("SELECT count(*) FROM trips").fetchone() == (0,)


async def test_request_is_validated(client: httpx.AsyncClient) -> None:
    assert (await submit(client, "")).status_code == 422
    assert (await client.post("/trips", json={})).status_code == 422


# --- GET /trips/{id} -----------------------------------------------------------------------------


async def test_get_a_queued_trip(client: httpx.AsyncClient) -> None:
    trip_id = (await submit(client)).json()["trip_id"]
    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert (trip["status"], trip["request"], trip["outcome"]) == ("queued", REQUEST, None)
    assert trip["days"] == [] and trip["city"] is None and trip["last_event_seq"] == 0


async def test_unknown_trips(client: httpx.AsyncClient) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert (await client.get(f"/trips/{missing}")).status_code == 404
    assert (await client.get(f"/trips/{missing}/events")).status_code == 404
    assert (await client.get("/trips/not-a-uuid")).status_code == 422


# --- the whole flow ------------------------------------------------------------------------------


async def test_post_then_stream_live_then_read_the_plan(
    client: httpx.AsyncClient, database_url: str, lakeside: dict[str, str]
) -> None:
    trip_id = (await submit(client)).json()["trip_id"]

    async def plan_soon() -> None:
        await asyncio.sleep(0.3)  # let the stream start listening on a trip with no events yet
        await run_trip(trip_id, planner(database_url))

    stream, _ = await asyncio.gather(client.get(f"/trips/{trip_id}/events"), plan_soon())
    assert stream.headers["content-type"].startswith("text/event-stream")
    received = parse_sse(stream.text)
    assert [(e["id"], e["event"]) for e in received] == [
        (1, "parsed"),
        (2, "retrieved"),
        (3, "solved"),
        (4, "rendered"),
        (None, "end"),
    ]
    assert received[2]["data"]["detail"].endswith("via routing")
    assert received[-1]["data"] == {"status": "done", "outcome": "planned", "mode": "full"}

    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert (trip["status"], trip["outcome"], trip["mode"]) == ("done", "planned", "full")
    assert trip["city"]["slug"] == "lakeside" and trip["last_event_seq"] == 4
    assert trip["walking_times"] == "real"
    assert trip["constraints"]["must_include"] == ["Blue Note Cellar"]
    assert len(trip["days"]) == 2 and all(d["hotel"] for d in trip["days"])
    stops = [s for d in trip["days"] for s in d["stops"]]
    assert "Blue Note Cellar" in {s["place"]["name"] for s in stops}
    club = next(s for s in stops if s["place"]["name"] == "Blue Note Cellar")
    assert club["reasons"] and club["reasons"][0].startswith("matched")
    assert all(s["arrival"] < s["departure"] for s in stops)
    assert [s["sequence"] for s in trip["days"][0]["stops"]] == list(
        range(1, len(trip["days"][0]["stops"]) + 1)
    )

    # Resuming replays only what came after, then ends.
    resumed = parse_sse(
        (await client.get(f"/trips/{trip_id}/events", headers={"Last-Event-ID": "2"})).text
    )
    assert [(e["id"], e["event"]) for e in resumed] == [
        (3, "solved"),
        (4, "rendered"),
        (None, "end"),
    ]
    caught_up = parse_sse((await client.get(f"/trips/{trip_id}/events?after=4")).text)
    assert [e["event"] for e in caught_up] == ["end"]
    bad = await client.get(f"/trips/{trip_id}/events", headers={"Last-Event-ID": "abc"})
    assert bad.status_code == 400


async def test_an_idle_stream_sends_heartbeats_until_the_trip_ends(
    client: httpx.AsyncClient, database_url: str
) -> None:
    trip_id = (await submit(client)).json()["trip_id"]
    sent = events.stream(trip_id, 0, heartbeat_seconds=0.1)
    assert (await anext(sent)).startswith("retry:")
    assert await anext(sent) == ": keepalive\n\n"  # queued, nothing happening
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("UPDATE trips SET status = 'failed' WHERE id = %s", (trip_id,))
        db.execute("SELECT pg_notify(%s, %s)", (EVENTS_CHANNEL, trip_id))
    rest = [chunk async for chunk in sent]
    assert parse_sse("".join(rest))[-1]["data"]["status"] == "failed"


def home_currency_of(database_url: str, trip_id: str) -> Any:
    with psycopg.connect(database_url) as db:
        row = db.execute("SELECT home_currency FROM trips WHERE id = %s", (trip_id,)).fetchone()
    return None if row is None else row[0]


async def test_the_home_currency_is_detected_saved_and_remembered(
    client: httpx.AsyncClient, database_url: str
) -> None:
    response = await submit(client, "a weekend in Lakeside", **{"Accept-Language": "en-GB,en"})
    assert home_currency_of(database_url, response.json()["trip_id"]) == "GBP"
    assert response.cookies.get("waypoint_home_currency") == "GBP"

    chosen = await client.post(
        "/trips",
        json={"request": "three nights in Lakeside", "home_currency": "JPY"},
        headers={"Accept-Language": "en-GB"},
    )
    assert home_currency_of(database_url, chosen.json()["trip_id"]) == "JPY"

    # The remembered choice wins over the browser's language next time.
    remembered = await client.post(
        "/trips",
        json={"request": "a night in Lakeside"},
        headers={"Accept-Language": "de-DE", "Cookie": "waypoint_home_currency=JPY"},
    )
    assert home_currency_of(database_url, remembered.json()["trip_id"]) == "JPY"
    bad = await client.post("/trips", json={"request": "x", "home_currency": "yen"})
    assert bad.status_code == 422


async def test_prices_show_the_home_equivalent_with_the_rates_source(
    client: httpx.AsyncClient, database_url: str, lakeside: dict[str, str]
) -> None:
    today = date.today()
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("UPDATE places SET price_minor = 30000 WHERE category = 'hotel'")
        db.execute(
            "INSERT INTO exchange_rates (source, rate_date, currency, per_usd)"
            " VALUES ('exchangerate-api', %s, 'USD', 1), ('exchangerate-api', %s, 'EUR', 0.92)",
            (today, today),
        )
    try:
        response = await client.post("/trips", json={"request": REQUEST, "home_currency": "EUR"})
        trip_id = response.json()["trip_id"]
        await run_trip(trip_id, planner(database_url))

        trip = (await client.get(f"/trips/{trip_id}", headers={"Accept-Language": "en"})).json()
        price = trip["days"][0]["hotel_price_per_night"]
        assert price["text"] == "$300.00 (≈ €276)" and price["home"]["currency"] == "EUR"
        assert trip["rates"] == {
            "rate_date": str(today),
            "attribution": "Rates By Exchange Rate API",
            "attribution_url": "https://www.exchangerate-api.com",
        }
        german = (await client.get(f"/trips/{trip_id}", headers={"Accept-Language": "de"})).json()
        assert german["days"][0]["hotel_price_per_night"]["display"] == "300,00\N{NO-BREAK SPACE}$"
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM exchange_rates")


async def test_without_a_home_currency_prices_show_alone_and_no_rates_note(
    client: httpx.AsyncClient, database_url: str, lakeside: dict[str, str]
) -> None:
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("UPDATE places SET price_minor = 30000 WHERE category = 'hotel'")
    trip_id = (await submit(client)).json()["trip_id"]  # no Accept-Language: nothing to go on
    await run_trip(trip_id, planner(database_url))
    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert trip["home_currency"] is None and trip["rates"] is None
    assert trip["days"][0]["hotel_price_per_night"]["text"] == "$300.00"


async def test_map_tiles_stop_at_the_monthly_cap(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.config import get_settings

    monkeypatch.setattr(get_settings(), "map_tile_monthly_limit", 1500)
    before = (await client.get("/map/allowance")).json()
    assert (before["used"], before["limit"], before["allowed"]) == (0, 1500, True)
    for requests in (1000, 600):
        reply = await client.post("/map/usage", json={"provider": "carto", "requests": requests})
        assert reply.status_code == 204
    after = (await client.get("/map/allowance")).json()
    assert (after["used"], after["allowed"]) == (1600, False)
    too_many = await client.post("/map/usage", json={"provider": "carto", "requests": 5000})
    assert too_many.status_code == 422  # one report can't push the count far


async def test_an_answer_continues_the_same_trip(
    client: httpx.AsyncClient, queue: InMemoryConnector, database_url: str
) -> None:
    trip_id = (await client.post("/trips", json={"request": "Six days in Tokyo"})).json()["trip_id"]
    url = f"/trips/{trip_id}/answer"
    assert (await client.post(url, json={"answer": "March 4"})).status_code == 409  # not asked yet
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "UPDATE trips SET status = 'done', outcome = 'clarify', question = 'When?',"
            " finished_at = now() WHERE id = %s",
            (trip_id,),
        )
    assert (await client.post(url, json={"answer": "   "})).status_code == 422
    assert (await client.post(url, json={"answer": " March 4, 2031 "})).status_code == 202
    assert (await client.post(url, json={"answer": "March 5"})).status_code == 409  # once only
    assert len(queue.jobs) == 2 and queue.jobs[2]["args"] == {"trip_id": trip_id}

    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert (trip["status"], trip["outcome"], trip["question"]) == ("queued", None, None)
    assert trip["request"] == "Six days in Tokyo"
    assert [(c["question"], c["answer"]) for c in trip["clarifications"]] == [
        ("When?", "March 4, 2031")
    ]
    with psycopg.connect(database_url, autocommit=True) as db:
        assert store.start(db, trip_id) == (
            "Six days in Tokyo\n\nYou asked: When?\nThe traveler answered: March 4, 2031"
        )
        # A question asked after parsing (an unknown city) saved constraints; saving again is fine.
        outcome = TripOutcome("x", ledger=Ledger(cap_usd=1), on_event=None)
        outcome.status = "clarify"
        outcome.constraints = TripConstraints(city="Tokyo", start_date=date(2031, 3, 4), nights=5)
        assert store.save_outcome(db, trip_id, outcome)
        db.execute("UPDATE trips SET status = 'running' WHERE id = %s", (trip_id,))
        assert store.save_outcome(db, trip_id, outcome)


async def test_a_queue_that_is_down_leaves_the_question_open(
    client: httpx.AsyncClient, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    trip_id = (await client.post("/trips", json={"request": "A week away"})).json()["trip_id"]
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "UPDATE trips SET status = 'done', outcome = 'clarify', question = 'Where?',"
            " finished_at = now() WHERE id = %s",
            (trip_id,),
        )

    class Down:
        async def defer_async(self, **kwargs: Any) -> int:
            raise ConnectionError("no queue")

    monkeypatch.setattr(jobs, "configure_task", lambda *a, **k: Down())
    response = await client.post(f"/trips/{trip_id}/answer", json={"answer": "Lisbon"})
    assert response.status_code == 503
    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert (trip["outcome"], trip["question"]) == ("clarify", "Where?")
    assert trip["clarifications"] == []
