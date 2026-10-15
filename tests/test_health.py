import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.api import main


def test_health_ok_when_migrated(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def revision(_: object) -> str:
        return "0001"

    monkeypatch.setattr(main, "schema_revision", revision)

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok", "schema_revision": "0001"}


def test_health_503_when_not_migrated(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def revision(_: object) -> None:
        return None

    monkeypatch.setattr(main, "schema_revision", revision)

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["database"] == "not_migrated"


def test_health_503_when_database_unreachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def revision(_: object) -> str:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(main, "schema_revision", revision)

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json()["database"] == "unreachable"
