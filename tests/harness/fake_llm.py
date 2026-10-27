"""A scripted stand-in for the LLM gateway: returns queued replies, records what it was sent, and
charges a fixed cost per call so ledgers and caps can be tested. No network, no spend."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from backend.llm.gateway import ChatResult, Ledger, ToolCall

Reply = ChatResult | Callable[[list[dict[str, Any]]], ChatResult]


def text(content: str) -> ChatResult:
    return ChatResult(content, (), "stop", "fake")


def as_json(data: dict[str, Any]) -> ChatResult:
    return text(json.dumps(data))


def tools(*calls: tuple[str, dict[str, Any]]) -> ChatResult:
    return ChatResult(
        None,
        tuple(
            ToolCall(f"call_{i}", name, json.dumps(args)) for i, (name, args) in enumerate(calls)
        ),
        "tool_calls",
        "fake",
    )


@dataclass
class FakeLLM:
    replies: list[Reply]
    cost_per_call: float = 0.01
    sent: list[dict[str, Any]] = field(default_factory=list)

    def chat(
        self, *, model: str, messages: list[dict[str, Any]], purpose: str, ledger: Ledger, **kw: Any
    ) -> ChatResult:
        from backend.llm.gateway import CallRecord

        ledger.check()
        self.sent.append(
            {"model": model, "messages": [dict(m) for m in messages], "purpose": purpose, **kw}
        )
        if not self.replies:
            raise AssertionError(f"FakeLLM ran out of replies at a {purpose} call")
        reply = self.replies.pop(0)
        result = reply(messages) if callable(reply) else reply
        ledger.calls.append(CallRecord(purpose, model, 100, 20, 0, self.cost_per_call, 0.0))
        return result
