"""Dev portal data (decision 12, part 2): cities with their quality, and the leaderboard."""

import json
from typing import Any

import httpx
import psycopg
import pyotp
import pytest

from tests.integration.test_auth import EMAIL, PASSWORD, client  # noqa: F401  (fixture)


async def test_cities_and_leaderboard_for_an_admin_only(
    client: tuple[httpx.AsyncClient, str],  # noqa: F811
    database_url: str,
) -> None:
    http, secret = client
    assert (await http.get("/admin/cities")).status_code == 401

    with psycopg.connect(database_url, autocommit=True) as db:
        city_id = db.execute(
            "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date, kind)"
            " VALUES ('portville', 'Portville', 'PT', 'Europe/Lisbon', 'EUR', '2031-01-01',"
            " 'on_demand') RETURNING id"
        ).fetchone()[0]  # type: ignore[index]
        for _ in range(2):
            db.execute(
                "INSERT INTO trips (raw_request, status, outcome, city_id)"
                " VALUES ('a trip', 'done', 'planned', %s)",
                (city_id,),
            )
        missed: Any = db.execute(
            "INSERT INTO trips (raw_request, status, outcome) VALUES ('Atlantis', 'done',"
            " 'unsupported_city') RETURNING id"
        ).fetchone()
        db.execute(
            "INSERT INTO trip_events (trip_id, seq, event_type, payload)"
            " VALUES (%s, 1, 'parsed', %s)",
            (missed[0], json.dumps({"detail": json.dumps({"city": "Atlantis"})})),
        )
    try:
        code = pyotp.TOTP(secret).now()
        await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})

        cities = {c["slug"]: c for c in (await http.get("/admin/cities")).json()}
        assert cities["portville"]["trips_planned"] == 2
        assert cities["portville"]["walking_routes"] is False

        board = (await http.get("/admin/leaderboard", params={"period": "7d"})).json()
        assert board["leaders"][0] == {
            "slug": "portville", "name": "Portville", "country": "PT", "trips": 2
        }  # fmt: skip
        assert [(u["city"], u["requests"]) for u in board["unmet"]] == [("Atlantis", 1)]
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM trips")
            db.execute("DELETE FROM cities WHERE slug = 'portville'")


async def test_costs_add_up_recorded_spend_and_show_live_balances(
    client: tuple[httpx.AsyncClient, str],  # noqa: F811
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.api import costs

    async def openrouter() -> costs.OpenRouterLive:
        return costs.OpenRouterLive(available=True, total_usd=2.09, remaining_usd=22.91)

    async def tavily() -> costs.TavilyLive:
        return costs.TavilyLive(available=False, problem="offline")

    monkeypatch.setattr(costs, "_openrouter", openrouter)
    monkeypatch.setattr(costs, "_tavily", tavily)
    costs._cache.clear()
    http, secret = client
    with psycopg.connect(database_url, autocommit=True) as db:
        for purpose, cost in (("parse", 0.02), ("extract", 0.01), ("explain", 0.03)):
            db.execute(
                "INSERT INTO llm_calls (purpose, model, prompt_tokens, completion_tokens,"
                " cached_tokens, cost_usd, seconds) VALUES (%s, 'm', 1, 1, 0, %s, 1)",
                (purpose, cost),
            )
        db.execute(
            "INSERT INTO spend_log (service, purpose, cost_usd) VALUES ('openrouter',"
            " 'evaluation', 0.5)"
        )
    try:
        code = pyotp.TOTP(secret).now()
        await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})
        month = (await http.get("/admin/costs")).json()
        assert month["recorded"]["month"]["by_purpose"] == {
            "planning": 0.05, "live checks": 0.01, "evaluation": 0.5
        }  # fmt: skip
        assert month["recorded"]["month"]["total_usd"] == 0.56
        assert month["openrouter"]["remaining_usd"] == 22.91
        assert month["tavily"] == {**month["tavily"], "available": False, "problem": "offline"}
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM llm_calls")
            db.execute("DELETE FROM spend_log")


async def test_the_catalog_finds_cities_by_name_and_country(
    client: tuple[httpx.AsyncClient, str],  # noqa: F811
    database_url: str,
) -> None:
    http, secret = client
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("DELETE FROM city_catalog")
        db.execute(
            "INSERT INTO city_catalog (geonames_id, name, ascii_name, country, admin1, region,"
            " lat, lon, population, timezone) VALUES"
            " (1, 'Portland', 'Portland', 'US', 'OR', 'Oregon', 45.5, -122.7, 650000,"
            "  'America/Los_Angeles'),"
            " (2, 'Portland', 'Portland', 'US', 'ME', 'Maine', 43.7, -70.3, 68000,"
            "  'America/New_York'),"
            " (3, 'Porto', 'Porto', 'PT', '17', 'Porto', 41.1, -8.6, 250000, 'Europe/Lisbon')"
        )
    try:
        code = pyotp.TOTP(secret).now()
        await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})
        hits = (await http.get("/admin/catalog", params={"q": "port"})).json()
        assert [(h["name"], h["region"]) for h in hits] == [
            ("Portland", "Oregon"), ("Porto", "Porto"), ("Portland", "Maine")
        ]  # fmt: skip
        us = (await http.get("/admin/catalog", params={"q": "port", "country": "us"})).json()
        assert {h["country"] for h in us} == {"US"} and len(us) == 2
        assert all(h["entry"] is None and h["loaded"] is False for h in hits)
        countries = (await http.get("/admin/catalog/countries")).json()
        assert countries == [{"country": "US", "cities": 2}, {"country": "PT", "cities": 1}]
    finally:
        with psycopg.connect(database_url, autocommit=True) as db:
            db.execute("DELETE FROM city_catalog")
