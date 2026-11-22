"""Portal build jobs (decision 12, part 5): queueing through the API, and a city's build stages."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pyotp
import pytest
from procrastinate.testing import InMemoryConnector

from backend.jobs.app import defer_app as jobs
from backend.jobs.builds import Builder, StepFailed, build
from backend.pipeline import cities
from tests.integration.test_auth import EMAIL, PASSWORD, client  # noqa: F401  (fixture)

CATALOG = (
    "INSERT INTO city_catalog (geonames_id, name, ascii_name, country, admin1, region, lat, lon,"
    " population, timezone) VALUES"
    " (11, 'Buildton', 'Buildton', 'PT', '17', 'Norte', 41.1, -8.6, 90000, 'Europe/Lisbon'),"
    " (12, 'Failville', 'Failville', 'PT', '17', 'Norte', 41.2, -8.5, 80000, 'Europe/Lisbon')"
)


@pytest.fixture
def queue() -> Iterator[InMemoryConnector]:
    connector = InMemoryConnector()
    with jobs.replace_connector(connector):
        yield connector


async def test_an_admin_queues_up_to_ten_cities(
    client: tuple[httpx.AsyncClient, str],  # noqa: F811
    database_url: str,
    queue: InMemoryConnector,
) -> None:
    http, secret = client
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(CATALOG)
    try:
        code = pyotp.TOTP(secret).now()
        await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})
        headers = {"X-CSRF-Token": http.cookies["waypoint_csrf"]}
        body = {"geonames_ids": [11, 12], "mode": "on_demand"}

        assert (await http.post("/admin/builds", json=body)).status_code == 403  # no CSRF header
        too_many = {"geonames_ids": list(range(11)), "mode": "curated"}
        assert (await http.post("/admin/builds", json=too_many, headers=headers)).status_code == 422

        created = await http.post("/admin/builds", json=body, headers=headers)
        assert created.status_code == 201
        job = created.json()
        assert [c["name"] for c in job["cities"]] == ["Buildton", "Failville"]
        assert all(c["status"] == "queued" for c in job["cities"])
        assert len(queue.jobs) == 2  # one build per city, so they run in parallel

        again = await http.post("/admin/builds", json=body, headers=headers)
        assert again.status_code == 409 and "already building" in again.json()["detail"]
        listed = (await http.get("/admin/builds")).json()
        assert [j["id"] for j in listed] == [job["id"]] and listed[0]["created_by"] == EMAIL
        estimate = (await http.get("/admin/builds/estimate", params={"cities": 2})).json()
        assert estimate["on_demand"]["cost_usd"] == [0, 0]
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM build_jobs")
            db.execute("DELETE FROM city_catalog")


def test_a_curated_build_records_each_stage_and_a_failure_stops_only_its_city(
    database_url: str, tmp_path: Path
) -> None:
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(CATALOG)
        job = db.execute("INSERT INTO build_jobs (mode) VALUES ('curated') RETURNING id").fetchone()
        ok, bad = (
            db.execute(
                "INSERT INTO build_job_cities (job_id, geonames_id, name, country)"
                " VALUES (%s, %s, %s, 'PT') RETURNING id",
                (job[0], g, name),  # type: ignore[index]
            ).fetchone()[0]
            for g, name in ((11, "Buildton"), (12, "Failville"))
        )

    ran: list[list[str]] = []

    def define(conn: psycopg.Connection[Any], geonames_id: int) -> str:
        slug = {11: "buildton-pt", 12: "failville-pt"}[geonames_id]
        entry = cities.CityDefinition(
            slug=slug, name=slug, country="PT", timezone="Europe/Lisbon",
            extract="norte-latest.osm.pbf", boundary_name=slug, boundary_admin_level="8",
            holiday_subdivision=None, extract_url="https://example.invalid/norte-latest.osm.pbf",
        )  # fmt: skip
        cities.save(conn, entry, geonames_id)
        return slug

    def fetch(url: str, path: Path) -> date | None:
        path.write_bytes(b"pbf")
        return date(2031, 5, 1)

    def run(args: list[str]) -> list[str]:
        ran.append(args)
        if args[1] == "failville-pt" and args[0].endswith("aspects"):
            raise StepFailed("out of memory")
        if args[0].endswith("ingest_osm"):
            with psycopg.connect(database_url, autocommit=True) as db:
                db.execute(
                    "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
                    " VALUES (%s, %s, 'PT', 'Europe/Lisbon', 'EUR', %s)",
                    (args[1], args[1], args[3]),
                )
        return [f"{args[0]} finished"]

    @contextmanager
    def connect() -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(database_url, autocommit=True) as conn:
            yield conn

    builder = Builder(connect=connect, run=run, fetch=fetch, define=define, raw=tmp_path)
    try:
        build(builder, ok)
        build(builder, bad)
        assert [
            "backend.pipeline.ingest_osm",
            "buildton-pt",
            "--snapshot-date",
            "2031-05-01",
        ] in ran
        assert ["backend.pipeline.ingest_wikivoyage", "buildton-pt", "--no-llm"] in ran
        with psycopg.connect(database_url) as db:
            done = db.execute(
                "SELECT status, slug, summary->>'places' FROM build_job_cities WHERE id = %s",
                (ok,),
            ).fetchone()
            assert done == ("done", "buildton-pt", "0")
            stages = [
                r[0]
                for r in db.execute(
                    "SELECT DISTINCT ON (stage) stage FROM build_events WHERE job_city_id = %s",
                    (ok,),
                )
            ]
            assert set(stages) == {
                "entry", "download", "places", "aspects", "descriptions", "embeddings",
                "walking graph", "summary",
            }  # fmt: skip
            failed = db.execute(
                "SELECT status, error FROM build_job_cities WHERE id = %s", (bad,)
            ).fetchone()
            assert failed == ("failed", "out of memory")
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM build_jobs")
            db.execute("DELETE FROM cities WHERE slug IN ('buildton-pt', 'failville-pt')")
            db.execute("DELETE FROM city_sources WHERE slug IN ('buildton-pt', 'failville-pt')")
            db.execute("DELETE FROM city_catalog")
