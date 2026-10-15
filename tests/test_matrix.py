from collections.abc import Iterator
from urllib.parse import parse_qs

import httpx
import pytest

from backend.config import get_settings
from backend.pipeline.matrix import fetch_durations, tiles


def test_small_matrix_is_one_tile() -> None:
    assert tiles(3, 1000) == [(range(3), range(3))]


def test_large_matrix_tiles_stay_under_the_cap_and_cover_every_cell() -> None:
    n, cap = 25, 10
    covered: set[tuple[int, int]] = set()
    for sources, destinations in tiles(n, cap):
        assert len(sources) + len(destinations) <= cap
        covered.update((i, j) for i in sources for j in destinations)
    assert covered == {(i, j) for i in range(n) for j in range(n)}


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "DATABASE_URL": "postgresql+psycopg://u:p@localhost/db",
        "OPENROUTER_API_KEY": "sk-or-test",
        "OSRM_MAX_TABLE_SIZE": "4",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def fake_osrm(request: httpx.Request) -> httpx.Response:
    """Duration = 10 * |i - j| for points numbered by their longitude; unroutable to point 4."""
    coords = request.url.path.split("/")[-1].split(";")
    numbers = [round(float(c.split(",")[0])) for c in coords]
    query = parse_qs(request.url.query.decode())
    sources = [int(k) for k in query["sources"][0].split(";")] if "sources" in query else None
    dests = (
        [int(k) for k in query["destinations"][0].split(";")] if "destinations" in query else None
    )
    src = [numbers[k] for k in sources] if sources else numbers
    dst = [numbers[k] for k in dests] if dests else numbers
    durations = [[None if 4 in (a, b) and a != b else 10.0 * abs(a - b) for b in dst] for a in src]
    return httpx.Response(200, json={"code": "Ok", "durations": durations})


@pytest.mark.usefixtures("small_cap")
def test_fetch_durations_stitches_tiles_back_into_one_matrix() -> None:
    points = [(float(i), 29.95) for i in range(5)]  # 5 points, cap 4: needs tiling
    with httpx.Client(base_url="http://osrm", transport=httpx.MockTransport(fake_osrm)) as client:
        matrix = fetch_durations(client, points)
    for i in range(5):
        for j in range(5):
            expected = None if 4 in (i, j) and i != j else 10.0 * abs(i - j)
            assert matrix[i][j] == expected, (i, j)
