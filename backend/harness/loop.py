"""The tool loop (spec: tool loop). Custom code, not a framework.

Send the conversation and the tool schemas; run whatever tools the model calls; append the
results; repeat until the model answers without calling a tool. Hard caps stop it regardless:
an iteration cap, a wall-clock cap, and a repeated-call detector that stops the loop when the same
tool is called with identical arguments twice in a row (a model stuck in a rut). The trip's ledger
cap is checked by the gateway before every call.
"""

import json
import time as clock
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from backend.config import get_settings
from backend.harness.tools import TOOLS, TripState, run_tool
from backend.llm.gateway import ChatClient, Ledger

StopReason = Literal["done", "iterations", "wall_clock", "repeated_call"]


@dataclass(frozen=True)
class LoopResult:
    stop_reason: StopReason
    iterations: int
    tool_calls: tuple[tuple[str, str], ...]  # (name, arguments) in order
    final_message: str | None


def run_loop(
    llm: ChatClient,
    ledger: Ledger,
    state: TripState,
    messages: list[dict[str, Any]],
    *,
    max_iterations: int | None = None,
    wall_clock_seconds: float | None = None,
    now: Callable[[], float] = clock.monotonic,
) -> LoopResult:
    settings = get_settings()
    max_iterations = max_iterations or settings.agent_max_iterations
    deadline = now() + (wall_clock_seconds or settings.agent_wall_clock_seconds)
    schemas = [t.schema() for t in TOOLS.values()]
    called: list[tuple[str, str]] = []

    for iteration in range(1, max_iterations + 1):
        if now() > deadline:
            return LoopResult("wall_clock", iteration - 1, tuple(called), None)
        result = llm.chat(
            model=settings.llm_model_primary,
            messages=messages,
            purpose="agent",
            ledger=ledger,
            tools=schemas,
            max_tokens=1500,
            reasoning_effort="low",
        )
        if not result.tool_calls:
            return LoopResult("done", iteration, tuple(called), result.content)
        messages.append(
            {
                "role": "assistant",
                "content": result.content or "",
                "tool_calls": [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.name, "arguments": c.arguments},
                    }
                    for c in result.tool_calls
                ],
            }
        )
        for call in result.tool_calls:
            signature = (call.name, _canonical(call.arguments))
            if called and called[-1] == signature:
                return LoopResult("repeated_call", iteration, tuple(called), None)
            called.append(signature)
            output = run_tool(state, call.name, call.arguments)
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": json.dumps(output)}
            )
    return LoopResult("iterations", max_iterations, tuple(called), None)


def _canonical(arguments: str) -> str:
    try:
        return json.dumps(json.loads(arguments or "{}"), sort_keys=True)
    except ValueError:
        return arguments
