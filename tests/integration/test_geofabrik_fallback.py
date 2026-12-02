"""Building a city from Geofabrik when the public Overpass servers are down: the resolver hands
the place to the fallback, which queues the builder's curated build (or joins one already
running) and waits until the city's places are loaded."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any

import httpx
import psycopg
import pytest

from backend.harness import cities as cities_module
from backend.harness.cities import Failed, Found, OnDemandCities
from backend.jobs.geofabrik_fallback import catalogue_city, fallback_builder
from backend.pipeline.on_demand import BuildFailed, Located

KYOTO = Located(
    name="Kyoto",
    display_name="Kyoto, Japan",
    country="JP",
    lat=35.0116,
    lon=135.7681,
    bbox=(135.6, 34.9, 135.9, 35.1),
    osm_ref="relation/357794",
)


def resolver(conn: psycopg.Connection[Any], fallback: Any) -> OnDemandCities:
    unused = httpx.Client()  # geocode and build_city are replaced: no request is made
    return OnDemandCities(
        conn, unused, lambda t: [], "m", lambda lat, lon: "Asia/Tokyo", date(2031, 1, 1), fallback
    )


def overpass_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cities_module, "geocode", lambda *a, **k: [KYOTO])

    def down(*a: Any, **k: Any) -> Any:
        raise BuildFailed("every Overpass server failed")

    monkeypatch.setattr(cities_module, "build_city", down)


def test_overpass_down_hands_the_city_to_the_fallback(
    conn: psycopg.Connection[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    overpass_down(monkeypatch)
    asked: list[Located] = []

    def built(place: Located, deadline: float | None) -> str:
        asked.append(place)
        return "kyoto-jp"

    found = resolver(conn, built).resolve("Kyoto", deadline_seconds=60)
    assert found == Found("kyoto-jp", built=True, counts={}, source="a Geofabrik extract")
    assert asked == [KYOTO]
    late = resolver(conn, lambda place, deadline: None).resolve("Kyoto")
    assert isinstance(late, Failed) and "carries on" in late.reason
    assert isinstance(resolver(conn, None).resolve("Kyoto"), Failed)  # no fallback: as before


@pytest.fixture
def catalogue(database_url: str) -> Iterator[str]:
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "INSERT INTO city_catalog (geonames_id, name, ascii_name, country, admin1, region,"
            " lat, lon, population, timezone) VALUES"
            " (1857910, 'Kyoto', 'Kyoto', 'JP', '22', 'Kyoto', 35.02, 135.75, 1459640, 'UTC'),"
            " (1863289, 'Hirakata', 'Hirakata', 'JP', '32', 'Osaka', 34.81, 135.65, 400000, 'UTC')"
        )
        yield database_url
        db.execute("DELETE FROM build_jobs")
        db.execute("DELETE FROM city_catalog WHERE geonames_id IN (1857910, 1863289)")


def connector(url: str) -> Any:
    @contextmanager
    def connect() -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(url) as conn:
            yield conn

    return connect


def test_the_city_is_found_in_the_catalogue(catalogue: str) -> None:
    with psycopg.connect(catalogue) as conn:
        assert catalogue_city(conn, KYOTO) == 1857910  # by name, not the nearest
        far = Located("Nowhere", "Nowhere", "JP", 10.0, 10.0, (0, 0, 0, 0), "node/1")
        assert catalogue_city(conn, far) is None


def test_a_build_is_queued_and_the_trip_waits_until_the_places_are_loaded(catalogue: str) -> None:
    deferred: list[str] = []

    def builder_reaches_the_graph(job_city: str) -> None:
        """Stands in for the builder service: a moment later, the places are loaded."""
        deferred.append(job_city)

        def run() -> None:
            time.sleep(0.2)
            with psycopg.connect(catalogue, autocommit=True) as db:
                db.execute(
                    "UPDATE build_job_cities SET status = 'running', stage = 'walking graph',"
                    " slug = 'kyoto-jp' WHERE id = %s",
                    (job_city,),
                )

        threading.Thread(target=run).start()

    build = fallback_builder(
        connector(catalogue), defer=builder_reaches_the_graph, poll_seconds=0.05
    )
    assert build(KYOTO, time.monotonic() + 5) == "kyoto-jp"
    assert len(deferred) == 1
    with psycopg.connect(catalogue) as conn:
        mode, llm = conn.execute("SELECT mode, llm_descriptions FROM build_jobs").fetchone()  # type: ignore[misc]
    assert (mode, llm) == ("curated", False)  # Geofabrik, no model calls

    # Another trip there joins the same build instead of queuing a second one.
    again = fallback_builder(connector(catalogue), defer=deferred.append, poll_seconds=0.05)
    assert again(KYOTO, time.monotonic() + 1) == "kyoto-jp"
    assert len(deferred) == 1


def test_a_build_slower_than_the_trip_gives_up_waiting(catalogue: str) -> None:
    build = fallback_builder(connector(catalogue), defer=lambda job: None, poll_seconds=0.05)
    assert build(KYOTO, time.monotonic() + 0.2) is None  # it stays queued for the builder
