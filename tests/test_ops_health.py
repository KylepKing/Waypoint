"""The Health section's Overpass checks: a server counts when it answers a real query, and one down
while another answers is a warning, since on-demand builds try the servers in turn."""

from typing import Literal

import httpx
import pytest

from backend.api.ops import Check, _overpass, _overpass_overall


def server(host: str, state: Literal["ok", "warn", "down"]) -> Check:
    return Check(name=f"Overpass · {host}", state=state, detail="no answer in 10 s")


def test_one_server_answering_turns_the_others_into_warnings() -> None:
    checks = _overpass_overall(
        [
            Check(name="Database", state="ok", detail="answers"),
            server("a", "down"),
            server("b", "ok"),
            server("c", "down"),
        ]
    )
    assert [c.state for c in checks] == ["ok", "warn", "ok", "warn"]
    assert checks[1].detail.endswith("builds use the servers that answer")


def test_none_answering_stays_down() -> None:
    checks = _overpass_overall([server("a", "down"), server("b", "down")])
    assert [c.state for c in checks] == ["down", "down"]


def test_a_server_counts_only_when_its_answer_has_data() -> None:
    data = httpx.Response(200, text='{"version": 0.6, "elements": []}')
    busy = httpx.Response(200, text="<html>rate limited</html>")
    assert _overpass(data) == "answers a query"
    with pytest.raises(ValueError, match="without data"):
        _overpass(busy)
