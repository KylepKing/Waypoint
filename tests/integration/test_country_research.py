"""Country research against fake Wikivoyage and Wikidata APIs and a real database: the lists
matched to the catalogue, kept and read back without the network, and the trip card's notable
cities, with population as the fallback when the research fails."""

from collections.abc import Callable
from typing import Any

import httpx
import psycopg

from backend.suggestions import research
from backend.suggestions.research import country_cities, notable

ARTICLE = """Japan.
==Cities==
* [[Tokyo]] - the capital
* [[Osaka]] - food
* [[Kyoto]] - temples
* [[Nara (city)|Nara]] - deer
* [[Atlantis]] - not a real city
==Other destinations==
* [[Mount Fuji]]
"""
ITEMS = {"Tokyo": "Q1490", "Osaka": "Q35765", "Kyoto": "Q34600", "Nara": "Q169134"}
SITELINKS = {"Q1490": 250, "Q35765": 190, "Q34600": 200, "Q169134": 120}
CATALOG = [  # geonames_id, name, lat, lon, population
    (1850147, "Tokyo", 35.69, 139.69, 8_336_599),
    (1848354, "Yokohama", 35.44, 139.64, 3_574_443),
    (1853909, "Osaka", 34.69, 135.50, 2_592_413),
    (1857910, "Kyoto", 35.02, 135.75, 1_459_640),
    (1855612, "Nara", 34.69, 135.80, 367_353),
    (9999999, "Nara", 36.00, 138.00, 1_200),  # a village of the same name
]


def fake_api(calls: list[str]) -> Callable[[httpx.Request], httpx.Response]:
    def handle(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        calls.append(request.url.host)
        assert request.headers["User-Agent"].startswith("Waypoint/")
        if request.url.host == "www.wikidata.org":
            entities: dict[str, Any] = {
                q: {
                    "sitelinks": {f"l{i}wiki": {} for i in range(SITELINKS[q])}
                    | {"jawikivoyage": {}}
                }
                for q in params["ids"].split("|")
            }
            return httpx.Response(200, json={"entities": entities})
        if params.get("prop") == "revisions":
            page = {"title": "Japan", "revisions": [{"slots": {"main": {"content": ARTICLE}}}]}
            return httpx.Response(200, json={"query": {"pages": [page]}})
        titles = params["titles"].split("|")
        pages = [
            {
                "title": t.removesuffix(" (city)"),
                "extract": f"{t.removesuffix(' (city)')} is a city.",
                "pageprops": {"wikibase_item": ITEMS[t.removesuffix(" (city)")]},
            }
            for t in titles
            if t.removesuffix(" (city)") in ITEMS
        ]
        redirects = [{"from": "Nara (city)", "to": "Nara"}] if "Nara (city)" in titles else []
        return httpx.Response(200, json={"query": {"pages": pages, "redirects": redirects}})

    return handle


def failing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500)


def load_catalog(conn: psycopg.Connection[Any]) -> None:
    conn.execute("DELETE FROM country_research")
    for gid, name, lat, lon, pop in CATALOG:
        conn.execute(
            "INSERT INTO city_catalog (geonames_id, name, ascii_name, country, region, lat, lon,"
            " population, timezone) VALUES (%s, %s, %s, 'JP', 'Kansai', %s, %s, %s, 'Asia/Tokyo')"
            " ON CONFLICT (geonames_id) DO NOTHING",
            (gid, name, name, lat, lon, pop),
        )


def test_research_is_matched_kept_and_read_back(conn: psycopg.Connection[Any]) -> None:
    load_catalog(conn)
    calls: list[str] = []
    with httpx.Client(transport=httpx.MockTransport(fake_api(calls))) as http:
        cities = country_cities(conn, http, "jp")
    assert [(c.name, c.listed_as, c.rank) for c in cities] == [
        ("Tokyo", "city", 1),
        ("Osaka", "city", 2),
        ("Kyoto", "city", 3),
        ("Nara", "city", 4),
    ]
    nara = cities[3]
    assert nara.geonames_id == 1855612  # the city, not the village
    assert nara.sitelinks == 120  # Wikipedias only
    assert nara.lead == "Nara is a city."
    assert nara.sources[0] == "https://en.wikivoyage.org/wiki/Nara_(city)"
    assert nara.embedding is None
    assert len(calls) == 3  # the article, the leads, the sitelinks

    with httpx.Client(transport=httpx.MockTransport(failing)) as offline:
        assert country_cities(conn, offline, "JP") == cities  # kept: no request made
        assert [c.name for c in notable(conn, offline, "JP", n=4)] == [
            "Tokyo",
            "Osaka",  # fame blends sitelinks with population
            "Kyoto",
            "Nara",
        ]


def test_failed_research_falls_back_to_population(
    conn: psycopg.Connection[Any], monkeypatch: Any
) -> None:
    load_catalog(conn)
    monkeypatch.setattr(research, "_sleep", lambda _s: None)
    with httpx.Client(transport=httpx.MockTransport(failing)) as offline:
        assert country_cities(conn, offline, "JP") == []
        assert [c.name for c in notable(conn, offline, "JP", n=3)] == [
            "Tokyo",
            "Yokohama",
            "Osaka",
        ]
