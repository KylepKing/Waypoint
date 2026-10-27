"""A throwaway, fully migrated database for tests that need real PostGIS.

Created next to the dev database (waypoint_test on the same server) and dropped afterwards. Every
test in this directory is skipped when no server is reachable, so unit runs stay offline.
"""

from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from alembic.config import Config

from alembic import command
from backend.config import get_settings
from backend.db.session import sync_database_url

TEST_DB = "waypoint_test"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    try:
        base = sync_database_url()
        admin = psycopg.connect(base, autocommit=True, connect_timeout=3)
    except Exception as exc:  # no settings, no server: nothing to test against
        pytest.skip(f"no database available: {exc}")
    server, _, _ = base.rpartition("/")
    url = f"{server}/{TEST_DB}"
    with admin:
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {TEST_DB}")

    mp = pytest.MonkeyPatch()
    mp.setenv("DATABASE_URL", url.replace("postgresql://", "postgresql+psycopg://", 1))
    get_settings.cache_clear()
    command.upgrade(Config("alembic.ini"), "head")
    yield url
    mp.undo()
    get_settings.cache_clear()
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection[Any]]:
    """A connection whose work is rolled back after each test."""
    with psycopg.connect(database_url) as connection:
        yield connection
        connection.rollback()


# Shared fixtures defined next to the tests that introduced them.
from tests.integration.test_solver_input import city  # noqa: E402, F401
