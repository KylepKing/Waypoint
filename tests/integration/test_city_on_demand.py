"""A trip to a city Waypoint doesn't have: geocoded from the traveler's words, built from (fake)
OpenStreetMap, then planned by the normal pipeline. Also: reusing a built city, asking which one
when the name is ambiguous, and basic mode when the build fails. Real database and solver,
scripted model, fake Nominatim and Overpass."""

import json
from collections.abc import Iterator
from datetime import date
from typing import Any

import httpx
import psycopg
import pytest

from backend.harness.cities import Ambiguous, Failed, Found, NotFound, OnDemandCities
from backend.harness.orchestrator import BASIC_NOTICE, plan_request
from backend.pipeline import matrix, on_demand
from backend.retrieval.repository import PlaceRepository
from tests.harness.fake_llm import FakeLLM, as_json, text, tools
from tests.integration.test_orchestrator import PARSED, search
from tests.integration.test_place_repository import TopicEmbedder
from tests.test_wikivoyage_api import FakeWikivoyage

LISBON_HIT = {
    "name": "Lisbon",
    "display_name": "Lisbon, Portugal",
    "addresstype": "city",
    "osm_type": "relation",
    "osm_id": 5400890,
    "importance": 0.82,
    "lat": "38.7077507",
    "lon": "-9.1365919",
    "boundingbox": ["38.6913994", "38.7967584", "-9.2298356", "-9.0863328"],
    "address": {"country_code": "pt"},
    "extratags": {"wikidata": "Q597"},
}
ALFAMA_HIT = {  # a neighbourhood inside Lisbon, recorded as its own settlement
    **LISBON_HIT,
    "name": "Alfama",
    "display_name": "Alfama, Lisbon, Portugal",
    "addresstype": "suburb",
    "osm_id": 999,
    "lat": "38.7115",
    "lon": "-9.1300",
}
EVERY_DAY = "Mo-Su 09:00-23:00"


def node(i: int, name: str, lat: float, lon: float, **tags: str) -> dict[str, Any]:
    return {"type": "node", "id": i, "lat": lat, "lon": lon, "tags": {"name": name, **tags}}


PLACES = [
    node(1, "Hotel Alfama", 38.7110, -9.1300, tourism="hotel", description="A quiet hotel"),
    node(2, "Museu do Fado", 38.7112, -9.1290, tourism="museum", opening_hours=EVERY_DAY,
         description="The history of fado", wikidata="Q100"),
    node(3, "Clube de Fado", 38.7114, -9.1295, amenity="bar", opening_hours=EVERY_DAY,
         description="Live jazz and fado every night"),
    node(4, "Cervejaria", 38.7108, -9.1305, amenity="restaurant", opening_hours=EVERY_DAY,
         description="Local food and seafood"),
    node(5, "Castelo Velho", 38.7116, -9.1302, historic="castle",
         description="Medieval walls and the history of the city"),  # no hours anywhere
]  # fmt: skip


WIKIVOYAGE = {
    "Lisbon": (
        "* {{see | name=Fado Museum | wikidata=Q100 | content=Two centuries of fado history. }}"
    ),
    "Lisbon/Alfama": (
        "* {{drink | name=Clube de Fado | lat=38.7114 | long=-9.1295"
        " | content=Live jazz and fado nightly in a vaulted cellar. }}"
    ),
}


class FakeOsm:
    """Nominatim, Overpass, Wikidata and Wikivoyage behind one transport. `overpass_status`
    other than 200 fails Overpass; `wikivoyage_status` fails Wikidata and Wikivoyage."""

    def __init__(
        self,
        hits: list[dict[str, Any]],
        overpass_status: int = 200,
        wikivoyage_status: int = 200,
    ):
        self.hits, self.overpass_status = hits, overpass_status
        self.overpass_calls = 0
        self.wikivoyage = FakeWikivoyage(
            WIKIVOYAGE, sitelinks={"Q597": "Lisbon"}, status=wikivoyage_status
        )

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "nominatim.openstreetmap.org":
            return httpx.Response(200, json=self.hits)
        if self.wikivoyage.handles(request):
            return self.wikivoyage.handle(request)
        self.overpass_calls += 1
        if self.overpass_status != 200:
            return httpx.Response(self.overpass_status)
        query = httpx.QueryParams(request.content.decode())["data"]
        return httpx.Response(200, json={"elements": [] if "out geom" in query else PLACES})


def encode(texts: list[str]) -> list[list[float]]:
    return [TopicEmbedder().embed(t) for t in texts]


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    """A connection whose builds commit (as in the worker); everything they added is removed."""
    with psycopg.connect(database_url) as conn:
        yield conn
        conn.rollback()
    with psycopg.connect(database_url, autocommit=True) as admin:
        admin.execute("DELETE FROM trips")
        admin.execute(
            "DELETE FROM places WHERE city_id IN (SELECT id FROM cities WHERE kind = 'on_demand')"
        )
        admin.execute("DELETE FROM cities WHERE kind = 'on_demand'")


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(on_demand, "_sleep", lambda seconds: None)
    monkeypatch.setattr(on_demand, "_hung", {})


def cities(conn: psycopg.Connection[Any], osm: FakeOsm) -> OnDemandCities:
    return OnDemandCities(
        conn,
        osm.client(),
        encode,
        "fake-topics",
        lambda lat, lon: "Europe/Lisbon",
        date(2031, 6, 1),
    )


def test_an_unknown_city_is_built_once_then_found_in_any_spelling(
    db: psycopg.Connection[Any],
) -> None:
    osm = FakeOsm([LISBON_HIT])
    built = cities(db, osm).resolve("Lisboa")
    assert isinstance(built, Found) and (built.slug, built.built) == ("lisbon-pt", True)
    assert built.counts["places"] == 5
    assert built.counts["wikivoyage"] == 2  # one by its Wikidata item, one by name and place
    described = db.execute(
        "SELECT name, description, description_source_url, description_retrieved_at IS NOT NULL"
        " FROM places WHERE description_source = 'wikivoyage' ORDER BY name"
    ).fetchall()
    assert described == [
        (
            "Clube de Fado",
            "Live jazz and fado nightly in a vaulted cellar.",
            "https://en.wikivoyage.org/wiki/Lisbon/Alfama",
            True,
        ),
        (
            "Museu do Fado",
            "Two centuries of fado history.",
            "https://en.wikivoyage.org/wiki/Lisbon",
            True,
        ),
    ]

    again = cities(db, FakeOsm([LISBON_HIT])).resolve("Lisbonne")  # same OSM object
    assert again == Found("lisbon-pt", built=False, counts={})
    inside = cities(db, FakeOsm([ALFAMA_HIT])).resolve("Alfama")  # within the built city
    assert inside == Found("lisbon-pt", built=False, counts={})


def test_a_name_shared_by_places_of_similar_standing_is_asked_about(
    db: psycopg.Connection[Any],
) -> None:
    portland_or = {
        **LISBON_HIT,
        "name": "Portland",
        "display_name": "Portland, Oregon, United States",
        "osm_id": 1,
        "importance": 0.70,
        "lat": "45.52",
        "lon": "-122.67",
        "address": {"country_code": "us"},
    }
    portland_me = {
        **portland_or,
        "display_name": "Portland, Maine, United States",
        "osm_id": 2,
        "importance": 0.60,
        "lat": "43.66",
        "lon": "-70.26",
    }
    asked = cities(db, FakeOsm([portland_or, portland_me])).resolve("Portland")
    assert asked == Ambiguous(
        "Which Portland do you mean: Portland, Oregon, United States or"
        " Portland, Maine, United States?"
    )
    minor = {**portland_me, "importance": 0.2}  # a much smaller namesake isn't a real question
    osm = FakeOsm([portland_or, minor])
    assert isinstance(cities(db, osm).resolve("Portland"), Found)


def test_a_city_is_built_without_wikivoyage_when_it_is_down(
    db: psycopg.Connection[Any],
) -> None:
    built = cities(db, FakeOsm([LISBON_HIT], wikivoyage_status=503)).resolve("Lisbon")
    assert isinstance(built, Found) and built.counts["wikivoyage"] == 0
    sources = db.execute(
        "SELECT DISTINCT description_source FROM places p JOIN cities c ON c.id = p.city_id"
        " WHERE c.kind = 'on_demand'"
    ).fetchall()
    assert sources == [("osm",)]


def test_a_name_that_isnt_a_place_or_a_failed_build_saves_nothing(
    db: psycopg.Connection[Any],
) -> None:
    assert isinstance(cities(db, FakeOsm([])).resolve("Atlantis"), NotFound)
    busy = FakeOsm([LISBON_HIT], overpass_status=502)
    failed = cities(db, busy).resolve("Lisbon")
    assert isinstance(failed, Failed) and "every Overpass server failed" in failed.reason
    assert busy.overpass_calls == 9  # three servers for density, then twice for the places
    assert db.execute("SELECT count(*) FROM cities WHERE kind = 'on_demand'").fetchone() == (0,)


LISBON_TRIP = {**PARSED, "city": "Lisbon", "interests": ["jazz", "history", "food"]}


def trip(conn: psycopg.Connection[Any], llm: FakeLLM, osm: FakeOsm) -> Any:
    """Planned with the real walking-time builder, as in the worker: a built city has no walking
    graph, so its times must be estimated without counting as a routing failure."""
    return plan_request(
        "Two days in Lisbon from June 4: fado, history and food",
        llm,
        PlaceRepository(conn, TopicEmbedder()),
        lambda ids: matrix.ensure_walking_times(conn, ids),
        today=date(2031, 6, 1),
        cities=cities(conn, osm),
    )


def test_a_trip_to_an_unknown_city_builds_it_and_plans_it(db: psycopg.Connection[Any]) -> None:
    llm = FakeLLM(
        [
            as_json({**LISBON_TRIP, "must_include": ["Clube de Fado", "Castelo Velho"]}),
            tools(search("jazz", "venue"), search("history", "attraction")),
            tools(search("food", "restaurant"), search("quiet", "hotel")),
            tools(("solve_itinerary", {})),
            text("Done."),
            text("Two days of fado in Lisbon."),
        ]
    )
    outcome = trip(db, llm, FakeOsm([LISBON_HIT]))
    assert (outcome.status, outcome.mode, outcome.city) == ("planned", "full", "lisbon-pt")
    assert outcome.city_built
    building = [detail for stage, detail in outcome.events if stage == "building"]
    assert building[0] == "looking up 'Lisbon'"
    assert building[1].startswith("built lisbon-pt from OpenStreetMap: 5 places, 3 with_hours")
    planned = {outcome.names[s.place_id] for d in outcome.result.days for s in d.stops}
    assert "Clube de Fado" in planned
    assert outcome.names[outcome.result.hotel_id] == "Hotel Alfama"

    # Walking times are estimates, labeled as such, and not a degradation (decision 8).
    assert (outcome.walking_estimate, outcome.walking_times) == ("no_route_data", "estimated")
    assert outcome.fallbacks == []
    facts = json.loads(llm.sent[-1]["messages"][1]["content"])
    assert (facts["walking_times"], facts["walking_times_why"]) == ("estimated", "no_route_data")
    stored = db.execute("SELECT count(*) FROM travel_times").fetchone()
    assert stored == (0,)  # estimates are never stored as real walking times

    # A place with no hours from any source is planned at typical hours and flagged (8b.5).
    castle = next(pid for pid, name in outcome.names.items() if name == "Castelo Velho")
    assert "Castelo Velho" in planned
    assert outcome.checks[castle].flag == "hours_unconfirmed"
    assert facts["live_checks"]["hours_unconfirmed"] == ["Castelo Velho"]


def test_an_ambiguous_city_asks_the_traveler(db: psycopg.Connection[Any]) -> None:
    other = {
        **LISBON_HIT,
        "display_name": "Lisbon, Ohio, United States",
        "osm_id": 7,
        "importance": 0.7,
        "lat": "40.77",
        "lon": "-80.77",
        "address": {"country_code": "us"},
    }
    outcome = trip(db, FakeLLM([as_json(LISBON_TRIP)]), FakeOsm([LISBON_HIT, other]))
    assert outcome.status == "clarify"
    assert outcome.question == (
        "Which Lisbon do you mean: Lisbon, Portugal or Lisbon, Ohio, United States?"
    )


def test_a_failed_build_falls_back_to_basic_mode(db: psycopg.Connection[Any]) -> None:
    llm = FakeLLM([as_json(LISBON_TRIP), text("Day 1: the Alfama. Day 2: Belém.")])
    outcome = trip(db, llm, FakeOsm([LISBON_HIT], overpass_status=504))
    assert (outcome.status, outcome.mode, outcome.fallbacks) == ("planned", "basic", ["basic"])
    assert outcome.explanation.startswith(BASIC_NOTICE)
    assert outcome.failure_reason.startswith("couldn't build Lisbon, Portugal")


def test_only_places_sharing_the_name_are_asked_about(db: psycopg.Connection[Any]) -> None:
    changchun = {**LISBON_HIT, "name": "Changchun", "osm_id": 7, "lat": "43.9", "lon": "125.3"}
    found = cities(db, FakeOsm([LISBON_HIT, changchun])).resolve("Lisbon")
    assert isinstance(found, Found)  # not "Which Lisbon: Lisbon or Changchun?"


def test_a_loaded_city_is_matched_in_the_country_the_traveler_named(
    db: psycopg.Connection[Any],
) -> None:
    cities(db, FakeOsm([LISBON_HIT])).resolve("Lisbon")
    repo = PlaceRepository(db, TopicEmbedder())
    assert repo.city_slug("Lisbon", "PT") == repo.city_slug("Lisbon") == "lisbon-pt"
    assert repo.city_slug("Lisbon", "US") is None
