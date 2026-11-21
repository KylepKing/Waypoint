"""Dev-portal sign-in against a real database (decision 12, part 1)."""

from collections.abc import AsyncIterator

import httpx
import psycopg
import pyotp
import pytest

from backend import accounts
from backend.api.main import app
from backend.db.session import get_engine, get_sessionmaker

EMAIL, PASSWORD = "admin@example.org", "a long test password"


@pytest.fixture
async def client(database_url: str) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    secret = accounts.new_totp_secret()
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute(
            "INSERT INTO users (email, password_hash, role, totp_secret)"
            " VALUES (%s, %s, 'admin', %s)",
            (EMAIL, accounts.hash_password(PASSWORD), secret),
        )
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, secret
    await get_engine().dispose()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("DELETE FROM users")  # sessions and audit links go with it
        db.execute("DELETE FROM audit_log")
        db.execute("DELETE FROM sign_in_failures")


async def test_sign_in_with_password_and_code_then_admin_then_sign_out(
    client: tuple[httpx.AsyncClient, str],
) -> None:
    http, secret = client
    wrong = await http.post("/auth/login", json={"email": EMAIL, "password": "nope"})
    assert wrong.status_code == 401
    asks = await http.post("/auth/login", json={"email": EMAIL.upper(), "password": PASSWORD})
    assert (asks.status_code, asks.json()["detail"]) == (401, "code required")
    assert (await http.get("/admin/overview")).status_code == 401

    code = pyotp.TOTP(secret).now()
    ok = await http.post("/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code})
    assert ok.status_code == 200 and ok.json() == {"email": EMAIL, "role": "admin"}
    assert "httponly" in ok.headers["set-cookie"].lower()
    assert (await http.get("/auth/me")).json()["email"] == EMAIL
    assert (await http.get("/admin/overview")).status_code == 200

    assert (await http.post("/auth/logout")).status_code == 403  # no CSRF header
    csrf = http.cookies["waypoint_csrf"]
    out = await http.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    assert out.status_code == 204
    http.cookies.clear()
    assert (await http.get("/auth/me")).status_code == 401


async def test_too_many_failures_stop_sign_ins_for_that_email(
    client: tuple[httpx.AsyncClient, str],
) -> None:
    http, secret = client
    for _ in range(5):
        await http.post("/auth/login", json={"email": EMAIL, "password": "nope"})
    code = pyotp.TOTP(secret).now()
    blocked = await http.post(
        "/auth/login", json={"email": EMAIL, "password": PASSWORD, "code": code}
    )
    assert blocked.status_code == 429
