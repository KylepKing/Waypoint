"""Gateway.chat against a fake HTTP transport: no real calls, no cost."""

import json
from collections.abc import Callable, Iterator

import httpx
import pytest

from backend.config import get_settings
from backend.llm.gateway import (
    BudgetExceeded,
    CircuitBreaker,
    CircuitOpen,
    Gateway,
    Ledger,
    LLMUnavailable,
    OutOfCredits,
)

OK_BODY = {
    "model": "anthropic/claude-opus-5",
    "choices": [
        {
            "finish_reason": "tool_calls",
            "message": {
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "search_places", "arguments": '{"query": "jazz"}'},
                    }
                ],
            },
        }
    ],
    "usage": {
        "prompt_tokens": 1200,
        "completion_tokens": 80,
        "prompt_tokens_details": {"cached_tokens": 1000},
        "cost": 0.0123,
    },
}


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in {
        "DATABASE_URL": "postgresql+psycopg://u:p@localhost/db",
        "OPENROUTER_API_KEY": "sk-or-test",
        "OPENROUTER_PROVIDER_ONLY": "anthropic",
        "LLM_MAX_RETRIES": "2",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def gateway(
    handler: Callable[[httpx.Request], httpx.Response], breaker: CircuitBreaker | None = None
) -> tuple[Gateway, list[dict[str, object]]]:
    sent: list[dict[str, object]] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    client = httpx.Client(base_url="https://llm.test", transport=httpx.MockTransport(record))
    return Gateway(client, breaker, sleep=lambda s: None), sent


def call(gw: Gateway, ledger: Ledger | None = None, **kw: object):  # type: ignore[no-untyped-def]
    return gw.chat(
        model="anthropic/claude-opus-5",
        messages=[{"role": "system", "content": "Be helpful."}, {"role": "user", "content": "hi"}],
        purpose="agent",
        ledger=ledger or Ledger(),
        **kw,  # type: ignore[arg-type]
    )


def test_tool_calls_usage_and_cost_come_back_and_are_recorded() -> None:
    gw, sent = gateway(lambda r: httpx.Response(200, json=OK_BODY))
    ledger = Ledger()
    result = call(gw, ledger, tools=[{"type": "function"}], reasoning_effort="low")
    (tool,) = result.tool_calls
    assert (tool.id, tool.name, json.loads(tool.arguments)) == (
        "call_1",
        "search_places",
        {"query": "jazz"},
    )
    assert (result.prompt_tokens, result.cached_tokens, result.cost_usd) == (1200, 1000, 0.0123)
    assert ledger.cost_usd == 0.0123 and ledger.calls[0].purpose == "agent"
    body = sent[0]
    assert body["provider"] == {"only": ["anthropic"]}
    assert body["reasoning"] == {"effort": "low"}
    assert "temperature" not in body  # Opus 5 doesn't take sampling parameters


def test_system_prompt_is_marked_for_caching() -> None:
    gw, sent = gateway(lambda r: httpx.Response(200, json=OK_BODY))
    call(gw)
    system = sent[0]["messages"][0]  # type: ignore[index]
    assert system["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert system["content"][0]["text"] == "Be helpful."


def test_server_errors_are_retried_then_succeed() -> None:
    replies = iter([httpx.Response(503), httpx.Response(429), httpx.Response(200, json=OK_BODY)])
    gw, sent = gateway(lambda r: next(replies))
    assert call(gw).cost_usd == 0.0123
    assert len(sent) == 3


def test_bad_request_is_not_retried() -> None:
    gw, sent = gateway(lambda r: httpx.Response(400, text="bad schema"))
    with pytest.raises(LLMUnavailable, match="bad schema"):
        call(gw)
    assert len(sent) == 1


def test_out_of_credits_is_fatal_at_once() -> None:
    gw, sent = gateway(lambda r: httpx.Response(402, text="limit reached"))
    with pytest.raises(OutOfCredits):
        call(gw)
    assert len(sent) == 1


def test_breaker_opens_after_repeated_failures_and_fails_fast() -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=2, reset_seconds=60, clock=lambda: now[0])
    gw, sent = gateway(lambda r: httpx.Response(500), breaker)
    for _ in range(2):
        with pytest.raises(LLMUnavailable):
            call(gw)
    calls_so_far = len(sent)
    with pytest.raises(CircuitOpen):
        call(gw)
    assert len(sent) == calls_so_far  # no request made while open
    now[0] = 61
    with pytest.raises(LLMUnavailable):  # half-open: one attempt goes through again
        call(gw)
    assert len(sent) > calls_so_far


def test_ledger_cap_stops_calls_before_they_are_made() -> None:
    gw, sent = gateway(lambda r: httpx.Response(200, json=OK_BODY))
    ledger = Ledger(cap_usd=0.02)
    call(gw, ledger)
    call(gw, ledger)  # 0.0123 spent, under the cap: allowed
    with pytest.raises(BudgetExceeded):
        call(gw, ledger)  # 0.0246 spent: refused
    assert len(sent) == 2
