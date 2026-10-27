"""The only module that calls a model provider (spec: module boundaries).

Phase 2 needs one thing from it: running a set of chat requests for the offline Wikivoyage
description pass. `run_chat_requests` uses OpenRouter's Batch API (half price) when the model has a
batch endpoint, and otherwise sends the requests directly at full price. Not every model does:
anthropic/claude-haiku-4.5 has none, despite a `:batch` entry in OpenRouter's model catalogue.

Phase 6 adds the interactive path, `Gateway.chat`: one call with tools or structured output,
retries with backoff, a circuit breaker, prompt caching on the stable system prompt, and a per-trip
`Ledger` that records every call and its cost and refuses calls past its cap. (The monthly budget
needs spend stored across runs; it arrives with the job tables in Phase 7.)
"""

import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from backend.config import get_settings

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = {"completed", "failed", "expired", "cancelled"}


@dataclass(frozen=True)
class BatchRequest:
    custom_id: str
    body: dict[str, Any]  # a /v1/chat/completions body; the batch supplies the model


@dataclass(frozen=True)
class BatchResult:
    custom_id: str
    content: str | None  # the assistant message, or None when the request failed
    error: str | None
    cost_usd: float
    tokens: int = 0  # prompt plus completion, as the provider reports them


class BatchFailed(RuntimeError):
    pass


class BatchUnsupported(BatchFailed):
    """The model has no batch endpoint on OpenRouter."""


class OutOfCredits(BatchFailed):
    """HTTP 402: the key's credit or limit is exhausted. Never retried."""


def run_chat_requests(
    model: str,
    requests: list[BatchRequest],
    *,
    resume_batch_id: str | None = None,
    on_submitted: Callable[[str], None] | None = None,
) -> list[BatchResult]:
    """One result per request: through the Batch API if the model supports it, else directly."""
    try:
        return run_chat_batch(
            model, requests, resume_batch_id=resume_batch_id, on_submitted=on_submitted
        )
    except BatchUnsupported:
        logger.info("%s has no batch endpoint; sending %d requests directly", model, len(requests))
        return run_chat_direct(model, requests)


def run_chat_direct(
    model: str, requests: list[BatchRequest], *, concurrency: int = 4
) -> list[BatchResult]:
    """Send chat requests one by one (a few at a time), retrying rate limits and server errors."""
    settings = get_settings()
    with (
        httpx.Client(
            base_url=settings.llm_base_url,
            headers=_headers(),
            timeout=settings.llm_timeout_seconds,
        ) as client,
        ThreadPoolExecutor(max_workers=concurrency) as pool,
    ):
        results = list(pool.map(lambda r: _chat_once(client, model, r), requests))
    logger.info(
        "%d direct requests: %d failed, $%.4f",
        len(results),
        sum(r.content is None for r in results),
        sum(r.cost_usd for r in results),
    )
    return results


def _chat_once(client: httpx.Client, model: str, request: BatchRequest) -> BatchResult:
    settings = get_settings()
    body: dict[str, Any] = {**request.body, "model": model}
    if settings.openrouter_provider_only:
        body["provider"] = {"only": [settings.openrouter_provider_only]}
    for attempt in range(settings.llm_max_retries + 1):
        try:
            response = client.post("/chat/completions", content=json.dumps(body))
        except httpx.TransportError as exc:
            status, detail = 0, str(exc)
        else:
            if response.status_code == 402:
                raise OutOfCredits(f"HTTP 402 from OpenRouter: {response.text[:500]}")
            if not (response.status_code == 429 or response.status_code >= 500):
                return _result(
                    {
                        "custom_id": request.custom_id,
                        "response": {
                            "status_code": response.status_code,
                            "body": response.json() if response.content else {},
                        },
                    }
                )
            status, detail = response.status_code, response.text[:200]
        if attempt < settings.llm_max_retries:
            time.sleep(2**attempt)
    return BatchResult(request.custom_id, None, f"gave up after HTTP {status}: {detail}", 0.0)


def _headers() -> dict[str, str]:
    key = get_settings().openrouter_api_key.get_secret_value()
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def run_chat_batch(
    model: str,
    requests: list[BatchRequest],
    *,
    resume_batch_id: str | None = None,
    poll_seconds: float = 30,
    on_submitted: Callable[[str], None] | None = None,
) -> list[BatchResult]:
    """Submit chat requests as one batch, wait for it, and return one result per request.

    Pass `resume_batch_id` to pick up a batch submitted by an earlier run instead of paying for a
    new one. Batches finish within 24 hours; OpenRouter's median is minutes.
    """
    settings = get_settings()
    with httpx.Client(
        base_url=settings.llm_base_url, headers=_headers(), timeout=settings.llm_timeout_seconds
    ) as client:
        batch_id = resume_batch_id or _submit(client, model, requests)
        if on_submitted is not None:
            on_submitted(batch_id)
        batch = _get(client, batch_id)
        while batch["status"] not in TERMINAL_STATUSES:
            logger.info("batch %s: %s", batch_id, batch["status"])
            time.sleep(poll_seconds)
            batch = _get(client, batch_id)

    if batch["status"] != "completed":
        raise BatchFailed(f"batch {batch_id} ended {batch['status']}")
    results = [_result(r) for r in batch.get("results") or []]
    logger.info(
        "batch %s completed: %d results, $%.4f",
        batch_id,
        len(results),
        sum(r.cost_usd for r in results),
    )
    return results


def _submit(client: httpx.Client, model: str, requests: list[BatchRequest]) -> str:
    settings = get_settings()
    # Key order matters: OpenRouter rejects a body whose `requests` comes before the other fields.
    payload: dict[str, Any] = {"endpoint": "/v1/chat/completions", "model": model}
    if settings.openrouter_provider_only:
        payload["provider"] = {"only": [settings.openrouter_provider_only]}
    payload["requests"] = [{"custom_id": r.custom_id, "body": r.body} for r in requests]
    response = client.post("/batches", content=json.dumps(payload))
    _raise_for_status(response)
    batch_id: str = response.json()["id"]
    logger.info("submitted batch %s with %d requests", batch_id, len(requests))
    return batch_id


def _get(client: httpx.Client, batch_id: str) -> dict[str, Any]:
    response = client.get(f"/batches/{batch_id}")
    _raise_for_status(response)
    batch: dict[str, Any] = response.json()
    return batch


def _raise_for_status(response: httpx.Response) -> None:
    """Like raise_for_status, but keeps OpenRouter's explanation, which says what was wrong."""
    if response.status_code == 402:
        raise OutOfCredits(f"HTTP 402 from OpenRouter: {response.text[:500]}")
    if response.status_code == 400 and "does not have a :batch endpoint" in response.text:
        raise BatchUnsupported(response.text[:500])
    if response.is_error:
        raise BatchFailed(f"HTTP {response.status_code} from OpenRouter: {response.text[:1000]}")


def _result(raw: dict[str, Any]) -> BatchResult:
    response = raw.get("response") or {}
    body = response.get("body") or {}
    if raw.get("error") or response.get("status_code", 200) >= 400:
        error = raw.get("error") or body.get("error") or f"HTTP {response.get('status_code')}"
        return BatchResult(raw["custom_id"], None, json.dumps(error), 0.0)
    choice = (body.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    usage = body.get("usage") or {}
    cost = float(usage.get("cost") or 0.0)
    tokens = int(usage.get("total_tokens") or 0)
    return BatchResult(raw["custom_id"], content, None, cost, tokens)


# --- interactive chat (Phase 6) ----------------------------------------------------------------


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text, exactly as the model wrote it


@dataclass(frozen=True)
class ChatResult:
    content: str | None
    tool_calls: tuple[ToolCall, ...]
    finish_reason: str | None
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0  # prompt tokens served from the provider's cache
    cost_usd: float = 0.0


@dataclass(frozen=True)
class CallRecord:
    purpose: str  # e.g. "parse", "agent", "explain"
    model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_usd: float
    seconds: float


class LLMUnavailable(RuntimeError):
    """The provider failed every retry, or the circuit breaker is open."""


class CircuitOpen(LLMUnavailable):
    pass


class BudgetExceeded(RuntimeError):
    """The trip's LLM spend reached its cap; no further calls are made."""


@dataclass
class Ledger:
    """Every LLM call one trip makes, and its spending cap (checked before each call)."""

    cap_usd: float | None = None
    calls: list[CallRecord] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(c.cost_usd for c in self.calls)

    @property
    def tokens(self) -> int:
        return sum(c.prompt_tokens + c.completion_tokens for c in self.calls)

    def check(self) -> None:
        if self.cap_usd is not None and self.cost_usd >= self.cap_usd:
            raise BudgetExceeded(f"spent ${self.cost_usd:.4f} of the ${self.cap_usd:.2f} cap")


class CircuitBreaker:
    """Opens after `threshold` consecutive failures and fails fast for `reset_seconds`, so a dead
    provider is skipped at once instead of timing out on every request (spec: degradation)."""

    def __init__(
        self, threshold: int, reset_seconds: float, clock: Callable[[], float] = time.monotonic
    ):
        self.threshold, self.reset_seconds, self._clock = threshold, reset_seconds, clock
        self.failures = 0
        self.opened_at: float | None = None

    def before_call(self) -> None:
        if self.opened_at is None:
            return
        if self._clock() - self.opened_at < self.reset_seconds:
            raise CircuitOpen(f"LLM provider failing; retrying after {self.reset_seconds:.0f}s")
        self.opened_at = None  # half-open: let one call through

    def succeeded(self) -> None:
        self.failures, self.opened_at = 0, None

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = self._clock()


class ChatClient(Protocol):
    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        purpose: str,
        ledger: Ledger,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        max_tokens: int = 2000,
        reasoning_effort: str | None = None,
    ) -> ChatResult: ...


class Gateway:
    """The interactive chat client. One instance can be shared; its breaker is per instance."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        breaker: CircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        settings = get_settings()
        self._client = client or httpx.Client(
            base_url=settings.llm_base_url,
            headers=_headers(),
            timeout=settings.llm_timeout_seconds,
        )
        self.breaker = breaker or CircuitBreaker(
            settings.circuit_breaker_threshold, settings.circuit_breaker_reset_seconds
        )
        self._sleep = sleep

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        purpose: str,
        ledger: Ledger,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
        max_tokens: int = 2000,
        reasoning_effort: str | None = None,
    ) -> ChatResult:
        ledger.check()
        self.breaker.before_call()
        settings = get_settings()
        body: dict[str, Any] = {
            "model": model,
            "messages": _cache_system_prompt(messages),
            "max_tokens": max_tokens,
            "usage": {"include": True},
        }
        if tools:
            body["tools"] = tools
        if response_format:
            body["response_format"] = response_format
        if reasoning_effort:
            body["reasoning"] = {"effort": reasoning_effort}
        if settings.openrouter_provider_only:
            body["provider"] = {"only": [settings.openrouter_provider_only]}

        started = time.monotonic()
        detail = ""
        for attempt in range(settings.llm_max_retries + 1):
            try:
                response = self._client.post("/chat/completions", content=json.dumps(body))
            except httpx.TransportError as exc:
                detail = f"{type(exc).__name__}: {exc}"
            else:
                if response.status_code == 402:
                    raise OutOfCredits(f"HTTP 402 from OpenRouter: {response.text[:500]}")
                if response.status_code < 400:
                    self.breaker.succeeded()
                    result = _chat_result(model, response.json())
                    ledger.calls.append(
                        CallRecord(
                            purpose,
                            model,
                            result.prompt_tokens,
                            result.completion_tokens,
                            result.cached_tokens,
                            result.cost_usd,
                            time.monotonic() - started,
                        )
                    )
                    return result
                detail = f"HTTP {response.status_code}: {response.text[:300]}"
                if response.status_code != 429 and response.status_code < 500:
                    break  # a malformed request fails the same way every time
            if attempt < settings.llm_max_retries:
                self._sleep(2**attempt)
        self.breaker.failed()
        raise LLMUnavailable(f"{purpose} call failed: {detail}")


def _cache_system_prompt(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark the system prompt as a cache breakpoint. It never changes between requests (and with
    tools it ends the stable prefix), so repeat calls read it from the provider cache."""
    out = []
    for i, message in enumerate(messages):
        if i == 0 and message.get("role") == "system" and isinstance(message.get("content"), str):
            message = {
                "role": "system",
                "content": [
                    {
                        "type": "text",
                        "text": message["content"],
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        out.append(message)
    return out


def _chat_result(model: str, body: dict[str, Any]) -> ChatResult:
    choice = (body.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = body.get("usage") or {}
    calls = tuple(
        ToolCall(c.get("id", ""), c["function"]["name"], c["function"].get("arguments") or "{}")
        for c in message.get("tool_calls") or []
    )
    return ChatResult(
        content=message.get("content"),
        tool_calls=calls,
        finish_reason=choice.get("finish_reason"),
        model=body.get("model", model),
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        cached_tokens=int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
        cost_usd=float(usage.get("cost") or 0.0),
    )
