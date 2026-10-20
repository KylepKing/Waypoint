"""The only module that calls a model provider (spec: module boundaries).

Phase 2 needs one thing from it: running a set of chat requests for the offline Wikivoyage
description pass. `run_chat_requests` uses OpenRouter's Batch API (half price) when the model has a
batch endpoint, and otherwise sends the requests directly at full price. Not every model does:
anthropic/claude-haiku-4.5 has none, despite a `:batch` entry in OpenRouter's model catalogue.

Phase 6 adds the interactive path: async chat with a circuit breaker, prompt caching and the
monthly budget.
"""

import json
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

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
