"""Verification evidence shared through Postgres (decision 13, finding 3): what one worker found
is found by another, until it expires."""

from collections.abc import Iterator
from datetime import date
from typing import Any

import psycopg
import pytest

from backend.llm.extraction import Finding
from backend.verification.providers.base import Evidence
from backend.verification.verifier import SharedEvidenceCache

KEY = ("web", "place-1", date(2031, 3, 4))
FOUND = Evidence(
    "place-1",
    Finding(status="open", confidence="high", evidence_quote="Open daily"),
    "https://x.example",
    "x.example",
    "web",
    "web",
)


@pytest.fixture
def connect(database_url: str) -> Iterator[Any]:
    yield lambda: psycopg.connect(database_url, autocommit=True)
    with psycopg.connect(database_url, autocommit=True) as db:
        db.execute("DELETE FROM evidence_cache")


def test_another_worker_finds_what_one_found(connect: Any) -> None:
    SharedEvidenceCache(connect=connect).put(KEY, [FOUND])
    other = SharedEvidenceCache(connect=connect)  # a second process: empty memory
    assert other.get(KEY) == [FOUND]
    assert SharedEvidenceCache(connect=connect, ttl_seconds=0).get(KEY) is None  # expired
    assert SharedEvidenceCache(connect=connect).get(("web", "place-2", KEY[2])) is None
