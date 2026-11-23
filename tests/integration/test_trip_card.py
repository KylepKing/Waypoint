"""The trip card through the API (decision 13): only real catalogue cities are accepted, the card
is kept and read as words; a trip at "suggest" takes the traveler's chosen cities; legs and
transfers come back in the trip view; and the public search finds countries and cities."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import psycopg
import pytest
from procrastinate.testing import InMemoryConnector

from tests.integration.test_api import client, queue  # noqa: F401  (fixtures)

TOKYO, KYOTO, NARA, PARIS = 1850147, 1857910, 1855612, 2988507
CATALOG = [
    (TOKYO, "Tokyo", "Tokyo", "JP", 35.69, 139.69, 9733276),
    (KYOTO, "Kyoto", "Kyoto", "JP", 35.02, 135.75, 1459640),
    (NARA, "Nara", "Nara", "JP", 34.69, 135.80, 367353),
    (PARIS, "Paris", "Île-de-France", "FR", 48.85, 2.35, 2138551),
]
CARD = {
    "country": "JP",
    "cities": [{"geonames_id": TOKYO, "nights": 3}, {"geonames_id": KYOTO, "nights": None}],
    "suggest_more": {"min": 1, "max": 2},
    "start_date": "2031-03-04",
    "nights": 7,
    "travelers": 2,
    "budget_amount": 3000,
    "budget_currency": "USD",
    "budget_per": "total",
    "interests": ["temples", "food"],
    "notes": "No fish, please",
}


@pytest.fixture
def catalog(database_url: str) -> Iterator[None]:
    with psycopg.connect(database_url, autocommit=True) as db:
        for gid, name, region, country, lat, lon, pop in CATALOG:
            db.execute(
                "INSERT INTO city_catalog (geonames_id, name, ascii_name, country, admin1, region,"
                " lat, lon, population, timezone) VALUES (%s, %s, %s, %s, '01', %s, %s, %s, %s,"
                " 'UTC') ON CONFLICT DO NOTHING",
                (gid, name, name, country, region, lat, lon, pop),
            )
        yield
        db.execute(
            "DELETE FROM city_catalog WHERE geonames_id = ANY(%s)", ([c[0] for c in CATALOG],)
        )


async def test_only_real_cities_in_the_cards_country_are_accepted(
    client: httpx.AsyncClient,  # noqa: F811
    queue: InMemoryConnector,  # noqa: F811
    catalog: None,
    database_url: str,
) -> None:
    unknown = {**CARD, "cities": [{"geonames_id": 999999999, "nights": 2}]}
    assert (await client.post("/trips", json={"card": unknown})).status_code == 422
    elsewhere = {**CARD, "cities": [{"geonames_id": PARIS, "nights": 2}]}
    response = await client.post("/trips", json={"card": elsewhere})
    assert response.status_code == 422 and "isn't in JP" in response.json()["detail"]
    too_long = {**CARD, "cities": [{"geonames_id": TOKYO, "nights": 9}]}
    assert (await client.post("/trips", json={"card": too_long})).status_code == 422

    created = await client.post("/trips", json={"card": CARD})
    assert created.status_code == 202 and len(queue.jobs) == 1
    trip = (await client.get(f"/trips/{created.json()['trip_id']}")).json()
    assert trip["request"].startswith("Trip card: Tokyo (3 nights), Kyoto, in JP.")
    assert "Suggest 1 to 2 more cities." in trip["request"]
    assert trip["request"].endswith("No fish, please")
    assert [c["name"] for c in trip["card"]["cities"]] == ["Tokyo", "Kyoto"]


async def test_a_trip_at_suggest_takes_the_chosen_cities(
    client: httpx.AsyncClient,  # noqa: F811
    queue: InMemoryConnector,  # noqa: F811
    catalog: None,
    database_url: str,
) -> None:
    trip_id = (await client.post("/trips", json={"card": CARD})).json()["trip_id"]
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "UPDATE trips SET status = 'done', outcome = 'suggest', finished_at = now(),"
            " open_slots = %s WHERE id = %s",
            (json.dumps({"min": 1, "max": 2, "nights": 4}), trip_id),
        )
        db.execute(
            "INSERT INTO trip_suggestions (trip_id, geonames_id, name, score, reasons, nights,"
            " travel) VALUES (%s, %s, 'Nara', 0.9, 'Deer and temples', 1, %s)",
            (
                trip_id,
                NARA,
                json.dumps(
                    {
                        "mode": "rail",
                        "minutes": 45,
                        "price_usd": "8.00",
                        "from_name": "Kyoto",
                        "day_trip_from": "Kyoto",
                        "loaded": False,
                        "country": "JP",
                        "matched": ["temples"],
                        "sources": [],
                    }
                ),
            ),
        )
    trip = (await client.get(f"/trips/{trip_id}")).json()
    (nara,) = trip["suggestions"]["cities"]
    assert trip["suggestions"]["country"] == "JP" and trip["suggestions"]["nights_left"] == 4
    assert (nara["name"], nara["day_trip_from"], nara["travel"]["mode"]) == (
        "Nara",
        "Kyoto",
        "rail",
    )

    url = f"/trips/{trip_id}/answer"
    paris = {"choices": [{"geonames_id": PARIS, "nights": 1}]}
    assert (await client.post(url, json=paris)).status_code == 422  # not in this trip's country
    chose = {"choices": [{"geonames_id": NARA, "nights": 1}]}
    assert (await client.post(url, json=chose)).status_code == 202
    assert (await client.post(url, json=chose)).status_code == 409  # once only
    with psycopg.connect(database_url, autocommit=True) as db:
        chosen, clarifications = db.execute(
            "SELECT chosen, clarifications FROM trips WHERE id = %s", (trip_id,)
        ).fetchone()  # type: ignore[misc]
        accepted = db.execute(
            "SELECT accepted FROM trip_suggestions WHERE trip_id = %s", (trip_id,)
        ).fetchone()
    assert chosen == [
        {"geonames_id": NARA, "name": "Nara", "region": "Nara", "country": "JP", "nights": 1}
    ]
    assert clarifications[-1]["answer"] == "Add: Nara (1 nights)."
    assert accepted == (True,)


async def test_the_trip_view_has_legs_and_transfers(
    client: httpx.AsyncClient,  # noqa: F811
    database_url: str,
) -> None:
    trip_id = (await client.post("/trips", json={"request": "Tokyo then Kyoto"})).json()["trip_id"]
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "UPDATE trips SET status = 'done', outcome = 'planned', finished_at = now()"
            " WHERE id = %s",
            (trip_id,),
        )
        for seq, name, start in ((1, "Tokyo", "2031-03-04"), (2, "Kyoto", "2031-03-07")):
            db.execute(
                "INSERT INTO trip_legs (trip_id, sequence, name, start_date, nights,"
                " budget_minor, budget_currency) VALUES (%s, %s, %s, %s, 3, 100000, 'USD')",
                (trip_id, seq, name, start),
            )
        db.execute(
            "INSERT INTO trip_transfers (trip_id, from_sequence, to_sequence, travel_date, mode,"
            " depart, arrive, minutes, distance_km, price_minor, price_currency, source)"
            " VALUES (%s, 1, 2, '2031-03-07', 'rail', '10:00', '12:45', 165, 365.0, 9500, 'USD',"
            " 'distance model')",
            (trip_id,),
        )
    trip = (await client.get(f"/trips/{trip_id}")).json()
    assert [(leg["sequence"], leg["name"]) for leg in trip["legs"]] == [(1, "Tokyo"), (2, "Kyoto")]
    (transfer,) = trip["transfers"]
    assert (transfer["from_name"], transfer["to_name"], transfer["mode"]) == (
        "Tokyo",
        "Kyoto",
        "rail",
    )
    assert transfer["estimated"] is True and transfer["price"]["currency"] == "USD"


async def test_the_public_search_finds_countries_and_cities(
    client: httpx.AsyncClient,  # noqa: F811
    catalog: None,
) -> None:
    hits: list[dict[str, Any]] = (await client.get("/places/search", params={"q": "jap"})).json()
    assert hits[0] == {"kind": "country", "code": "JP", "name": "Japan"}
    kyoto = (await client.get("/places/search", params={"q": "kyo"})).json()
    assert {"kind": "city", "name": "Kyoto", "country": "JP"}.items() <= kyoto[0].items()
    in_japan = (await client.get("/countries/JP/cities/search", params={"q": "na"})).json()
    assert [c["name"] for c in in_japan] == ["Nara"]
    assert (await client.get("/countries/ZZ/cities/search", params={"q": "a"})).status_code == 404
