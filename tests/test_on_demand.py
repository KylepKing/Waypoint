"""The on-demand build's lookups against fake Nominatim and Overpass servers: which results count
as a city, slugs for any script, and the Overpass queries. No network, no database."""

from typing import Any

import httpx
import pytest
import shapely

from backend.config import get_settings
from backend.pipeline.ingest_osm import Place
from backend.pipeline.on_demand import (
    USER_AGENT,
    BuildFailed,
    Located,
    _lines_query,
    _places_query,
    fetch_extract,
    geocode,
    most_notable,
    place_name,
)
from tests.test_wikivoyage_api import FakeWikivoyage


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry pauses take no real time in tests (a test that checks them installs its own)."""
    from backend.pipeline import on_demand

    monkeypatch.setattr(on_demand, "_sleep", lambda seconds: None)
    monkeypatch.setattr(on_demand, "_hung", {})


LISBON = {
    "name": "Lisbon",
    "display_name": "Lisbon, Portugal",
    "addresstype": "city",
    "osm_type": "relation",
    "osm_id": 5400890,
    "lat": "38.7077507",
    "lon": "-9.1365919",
    "boundingbox": ["38.6913994", "38.7967584", "-9.2298356", "-9.0863328"],
    "address": {"city": "Lisbon", "country_code": "pt"},
}


def nominatim(results: list[dict[str, Any]], status: int = 200) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["User-Agent"] == USER_AGENT  # Nominatim's policy
        assert request.url.params["format"] == "jsonv2"
        return httpx.Response(status, json=results)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_user_agent_carries_the_operators_contact_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.pipeline.on_demand import user_agent

    assert user_agent() == USER_AGENT
    monkeypatch.setattr(get_settings(), "api_contact", "ops@example.org")
    assert user_agent() == "Waypoint/0.1 (travel planner; on-demand city build; ops@example.org)"


def test_geocoding_keeps_settlements_with_a_country() -> None:
    street = {**LISBON, "addresstype": "road", "name": "Rua de Lisboa"}
    nameless_country = {**LISBON, "address": {}}
    found = geocode("Lisboa", nominatim([street, LISBON, nameless_country]))
    assert found == [
        Located(
            name="Lisbon",
            display_name="Lisbon, Portugal",
            country="PT",
            lat=38.7077507,
            lon=-9.1365919,
            bbox=(-9.2298356, 38.6913994, -9.0863328, 38.7967584),
            osm_ref="relation/5400890",
        )
    ]


TOKYO = {  # as Nominatim returns it: a province, linked to its city, out to the Pacific islands
    **LISBON,
    "name": "Tokyo",
    "addresstype": "province",
    "osm_id": 1543125,
    "lat": "35.6768601",
    "lon": "139.7638947",
    "boundingbox": ["20.2145811", "35.8984245", "135.8536855", "154.2055410"],
    "address": {"country_code": "jp"},
    "extratags": {"linked_place": "city"},
}


def test_a_city_filed_as_a_province_counts_and_only_its_centre_is_used() -> None:
    (tokyo,) = geocode("Tokyo", nominatim([TOKYO]))
    assert tokyo.boxed and tokyo.slug == "tokyo-jp"
    west, south, east, north = tokyo.bbox
    assert 35.5 < south < 35.6 < 35.7 < north < 35.8 and 139.6 < west < 139.7 < east < 140
    assert "area(" not in _places_query(tokyo)  # the box, not the boundary


def test_a_state_or_a_real_country_is_not_a_city_but_a_tiny_country_is() -> None:
    state = {**TOKYO, "addresstype": "state", "extratags": {"linked_place": "state"}}
    japan = {**TOKYO, "addresstype": "country", "extratags": {"linked_place": "country"}}
    monaco = {
        **LISBON,
        "name": "Monaco",
        "addresstype": "country",
        "address": {"country_code": "mc"},
    }
    found = geocode("x", nominatim([state, japan, monaco]))
    assert [f.name for f in found] == ["Monaco"]


def test_a_dense_citys_places_are_capped_by_how_well_documented_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.pipeline import on_demand

    monkeypatch.setattr(on_demand, "MAX_PLACES", 20)
    here = Located("Tokyo", "", "JP", 35.68, 139.76, (139.6, 35.5, 139.9, 35.8), "relation/1")

    def place(i: int, category: str, **tags: str) -> Place:
        return Place(f"node/{i}", str(i), category, shapely.Point(139.76, 35.68 + i / 1e4), tags)

    cafes = [place(i, "restaurant") for i in range(100)]
    famous = [place(500 + i, "restaurant", wikidata="Q1") for i in range(3)]
    museums = [place(600 + i, "attraction") for i in range(10)]
    kept = most_notable([*cafes, *famous, *museums], here)
    assert len(kept) == 20
    assert {p.osm_id for p in famous} <= {p.osm_id for p in kept}  # documented beats nearer
    assert sum(p.category == "attraction" for p in kept) >= 7  # restaurants can't crowd them out


def test_names_without_latin_letters_use_the_english_one() -> None:
    assert place_name({"name": "東京タワー", "name:en": "Tokyo Tower"}) == "Tokyo Tower"
    assert place_name({"name": "Museu do Fado", "name:en": "Fado Museum"}) == "Museu do Fado"
    assert place_name({"name": "寿司"}) == "寿司"


def test_a_geocoder_failure_is_a_build_failure() -> None:
    with pytest.raises(BuildFailed):
        geocode("Lisbon", nominatim([], status=503))


@pytest.mark.parametrize(
    ("name", "country", "slug"),
    [
        ("Lisbon", "PT", "lisbon-pt"),
        ("São Paulo", "BR", "sao-paulo-br"),
        ("東京", "JP", "relation-1-jp"),
    ],
)
def test_slugs_work_for_any_script(name: str, country: str, slug: str) -> None:
    located = Located(name, name, country, 0, 0, (0, 0, 1, 1), "relation/1")
    assert located.slug == slug


def test_queries_use_the_city_boundary_or_else_its_box() -> None:
    by_relation = Located("Lisbon", "", "PT", 0, 0, (-9.2, 38.6, -9.0, 38.8), "relation/5400890")
    assert "area(id:3605400890)->.city;" in _places_query(by_relation)
    assert 'nwr["amenity"]["amenity"!~"^(' in _places_query(by_relation)
    assert "out center tags;" in _places_query(by_relation)
    by_node = Located("Hamlet", "", "PT", 0, 0, (-9.2, 38.6, -9.0, 38.8), "node/42")
    assert "area(" not in _places_query(by_node)
    assert "(38.6,-9.2,38.8,-9.0)" in _lines_query(by_node)
    assert "out geom;" in _lines_query(by_node)


def overpass(
    places: list[dict[str, Any]],
    lines: list[dict[str, Any]] | int,
    wikivoyage: FakeWikivoyage | None = None,
) -> httpx.Client:
    """Overpass, plus Wikidata and Wikivoyage: `wikivoyage`, or not found without it."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in ("www.wikidata.org", "en.wikivoyage.org"):
            return wikivoyage.handle(request) if wikivoyage else httpx.Response(404)
        assert str(request.url) in get_settings().overpass_urls
        query = httpx.QueryParams(request.content.decode())["data"]
        if "out geom" in query:
            if isinstance(lines, int):
                return httpx.Response(lines)
            return httpx.Response(200, json={"elements": lines})
        return httpx.Response(200, json={"elements": places})

    return httpx.Client(transport=httpx.MockTransport(handler))


ELEMENTS: list[dict[str, Any]] = [
    {
        "type": "node",
        "id": 1,
        "lat": 38.71,
        "lon": -9.14,
        "tags": {"name": "Museu do Fado", "tourism": "museum"},
    },
    {
        "type": "way",
        "id": 2,
        "center": {"lat": 38.70, "lon": -9.13},
        "tags": {"name": "Cervejaria", "amenity": "restaurant"},
    },
    {"type": "node", "id": 3, "lat": 38.7, "lon": -9.1, "tags": {"amenity": "bar"}},  # no name
    {"type": "way", "id": 4, "tags": {"name": "No centre", "tourism": "museum"}},
]


def test_places_and_features_come_through_the_curated_rules() -> None:
    lines = [
        {
            "type": "way",
            "id": 9,
            "tags": {"highway": "primary"},
            "geometry": [{"lat": 38.7, "lon": -9.14}, {"lat": 38.71, "lon": -9.13}],
        }
    ]
    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    extract = fetch_extract(located, overpass(ELEMENTS, lines))
    assert [(p.osm_id, p.category) for p in extract.places] == [
        ("node/1", "attraction"),
        ("way/2", "restaurant"),
    ]
    kinds = sorted(kind for _, kind, _ in extract.features)
    assert kinds == ["bar", "poi", "poi", "poi", "road_major"]  # the unnamed bar still counts


def test_without_street_lines_the_places_still_come_through() -> None:
    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    extract = fetch_extract(located, overpass(ELEMENTS, 504))
    assert len(extract.places) == 2


def test_a_busy_overpass_server_is_skipped_for_the_next_one() -> None:
    first, second = get_settings().overpass_urls[:2]
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if str(request.url) == first:
            return httpx.Response(502)
        query = httpx.QueryParams(request.content.decode())["data"]
        if "out geom" in query and str(request.url) == second:
            # A timed-out query answers 200 with partial results and a remark: not good enough.
            return httpx.Response(200, json={"elements": [], "remark": "runtime error: timed out"})
        return httpx.Response(200, json={"elements": ELEMENTS if "center" in query else []})

    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    extract = fetch_extract(located, httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(extract.places) == 2
    assert asked[:2] == [first, second]  # the places query moved on from the 502
    assert len(asked) == 7  # density: 502, then answered; lines: 502, timed out, the third server


def test_a_query_overpass_rejects_stops_at_once() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="parse error")

    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    with pytest.raises(BuildFailed, match="rejected"):
        fetch_extract(located, httpx.Client(transport=httpx.MockTransport(handler)))


def test_busy_servers_are_tried_again_after_a_pause_within_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.pipeline import on_demand

    paused: list[float] = []
    monkeypatch.setattr(on_demand, "_sleep", paused.append)
    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] <= 3:  # every server busy the first time round
            return httpx.Response(429)
        return httpx.Response(200, json={"elements": ELEMENTS})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    assert len(on_demand._overpass(_places_query(located), client)) == len(ELEMENTS)
    assert paused == [get_settings().overpass_retry_seconds] and calls[0] == 4

    # With the deadline nearly up there's no second round, and no query starts at all.
    import time

    calls[0], paused[:] = 0, []
    with pytest.raises(BuildFailed, match="out of time"):
        on_demand._overpass(_places_query(located), client, deadline=time.monotonic() + 5)
    assert calls[0] == 0 and paused == []


def test_a_server_that_hangs_is_skipped_for_the_queries_after() -> None:
    first, second = get_settings().overpass_urls[:2]
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if str(request.url) == first:
            raise httpx.ReadTimeout("hung", request=request)
        return httpx.Response(200, json={"elements": []})

    located = Located("Lisbon", "", "PT", 0, 0, (0, 0, 1, 1), "relation/5400890")
    fetch_extract(located, httpx.Client(transport=httpx.MockTransport(handler)))
    assert asked == [first, second, second, second]  # one timeout, not one per query
