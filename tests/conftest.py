"""Shared fixtures. Unit tests never touch a real database or the developer's .env."""

from collections.abc import AsyncIterator, Iterator

import pytest
from fastapi.testclient import TestClient

from backend.api.main import app
from backend.db.session import get_session


async def _no_session() -> AsyncIterator[None]:
    yield None


@pytest.fixture
def client() -> Iterator[TestClient]:
    """A client for the app with the database session stubbed out.

    Not used as a context manager, so the lifespan (settings load, engine dispose) does not run.
    """
    app.dependency_overrides[get_session] = _no_session
    yield TestClient(app)
    app.dependency_overrides.clear()
