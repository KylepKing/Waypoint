"""The tool loop's caps and plumbing, with a scripted model and a stub tool. No database."""

import json
from collections.abc import Iterator
from typing import Any

import pytest

from backend.config import get_settings
from backend.harness import loop, tools
from backend.llm.gateway import Ledger
from tests.harness.fake_llm import FakeLLM, text
from tests.harness.fake_llm import tools as calls


@pytest.fixture(autouse=True)
def stub_tools(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    def echo(state: Any, args: dict[str, Any]) -> dict[str, Any]:
        seen.append(args)
        if args.get("boom"):
            raise KeyError("boom")
        return {"ok": args}

    stub = tools.Tool("echo", "test tool", tools._object({}), echo)
    monkeypatch.setattr(loop, "TOOLS", {"echo": stub})
    monkeypatch.setattr(tools, "TOOLS", {"echo": stub})
    for name, value in {
        "DATABASE_URL": "postgresql://x/y",
        "OPENROUTER_API_KEY": "sk-or-x",
    }.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield seen
    get_settings.cache_clear()


def run(llm: FakeLLM, **kw: Any) -> tuple[loop.LoopResult, list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
    ]
    return loop.run_loop(llm, Ledger(), None, messages, **kw), messages  # type: ignore[arg-type]


def test_runs_tools_until_the_model_answers() -> None:
    llm = FakeLLM([calls(("echo", {"n": 1})), calls(("echo", {"n": 2})), text("done")])
    result, messages = run(llm)
    assert (result.stop_reason, result.iterations, result.final_message) == ("done", 3, "done")
    assert [m["role"] for m in messages[2:]] == ["assistant", "tool", "assistant", "tool"]
    assert json.loads(messages[3]["content"]) == {"ok": {"n": 1}}
    assert messages[2]["tool_calls"][0]["function"]["name"] == "echo"
    assert llm.sent[0]["tools"][0]["function"]["strict"] is True


def test_iteration_cap() -> None:
    llm = FakeLLM([calls(("echo", {"n": i})) for i in range(10)])
    result, _ = run(llm, max_iterations=3)
    assert (result.stop_reason, result.iterations, len(llm.sent)) == ("iterations", 3, 3)


def test_identical_call_twice_in_a_row_stops_the_loop() -> None:
    llm = FakeLLM([calls(("echo", {"a": 1, "b": 2})), calls(("echo", {"b": 2, "a": 1})), text("x")])
    result, _ = run(llm)
    assert result.stop_reason == "repeated_call" and len(llm.sent) == 2


def test_wall_clock_cap() -> None:
    ticks = iter([0.0, 1.0, 100.0])
    llm = FakeLLM([calls(("echo", {"n": 1})), text("never reached")])
    result, _ = run(llm, wall_clock_seconds=10, now=lambda: next(ticks))
    assert result.stop_reason == "wall_clock" and len(llm.sent) == 1


def test_tool_errors_go_back_to_the_model() -> None:
    llm = FakeLLM([calls(("echo", {"boom": True}), ("nope", {})), text("recovered")])
    result, messages = run(llm)
    assert result.stop_reason == "done"
    assert "KeyError" in json.loads(messages[3]["content"])["error"]
    assert "no tool named" in json.loads(messages[4]["content"])["error"]
