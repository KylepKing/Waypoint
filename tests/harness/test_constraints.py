from datetime import date, time

import pytest

from backend.harness import prompts
from backend.harness.constraints import ClarificationNeeded, parse_request
from backend.llm.gateway import Ledger
from backend.money import Money
from tests.harness.fake_llm import FakeLLM, as_json, text

TODAY = date(2031, 3, 1)
GOOD = {
    "status": "ok",
    "question": "",
    "city": "Riverton",
    "start_date": "2031-03-12",
    "nights": 3,
    "travelers": 2,
    "budget_amount": 1600,
    "budget_currency": "USD",
    "interests": ["live jazz", " history "],
    "lodging_prefs": ["quiet"],
    "day_start": "09:00",
    "day_end": "22:00",
    "must_include": ["Blue Note Cellar"],
    "must_avoid": [],
}


def parse(llm: FakeLLM, request: str = "3 nights in Riverton for two") -> object:
    return parse_request(request, llm, Ledger(), today=TODAY, cities=["Riverton", "Lakeside"])


def test_a_clear_request_parses_in_one_call() -> None:
    llm = FakeLLM([as_json(GOOD)])
    c = parse(llm)
    assert c.city == "Riverton" and c.start_date == date(2031, 3, 12)  # type: ignore[attr-defined]
    assert c.budget == Money(160_000, "USD")  # type: ignore[attr-defined]
    assert c.interests == ["live jazz", "history"]  # type: ignore[attr-defined]
    assert c.day_end == time(22)  # type: ignore[attr-defined]
    system = llm.sent[0]["messages"][0]["content"]
    assert "Today is 2031-03-01" in system and "Riverton, Lakeside" in system
    assert llm.sent[0]["response_format"]["json_schema"]["strict"] is True


def test_an_invalid_answer_is_retried_once_with_the_error() -> None:
    llm = FakeLLM([as_json({**GOOD, "nights": 40}), as_json(GOOD)])
    assert parse(llm).nights == 3  # type: ignore[attr-defined]
    retry = llm.sent[1]["messages"]
    assert retry[-1]["role"] == "user" and "nights" in retry[-1]["content"]


def test_two_failures_become_a_clarifying_question() -> None:
    llm = FakeLLM([as_json({**GOOD, "day_start": "23:00"}), text("not json at all")])
    with pytest.raises(ClarificationNeeded, match="where you're going"):
        parse(llm)
    assert len(llm.sent) == 2  # never a third call


def test_the_model_can_ask_outright() -> None:
    llm = FakeLLM([as_json({**GOOD, "status": "clarify", "question": "Which dates?"})])
    with pytest.raises(ClarificationNeeded) as raised:
        parse(llm, "somewhere warm sometime")
    assert raised.value.question == "Which dates?"


def test_prompts_carry_a_version() -> None:
    prompt = prompts.load("parse")
    assert prompt.id == "parse@v6"
    assert "$today" not in prompt.render(today=TODAY, cities="X")


def test_a_budget_with_only_a_number_waits_for_its_currency() -> None:
    c = parse(FakeLLM([as_json({**GOOD, "budget_amount": 1200, "budget_currency": None})]))
    assert c.budget is None and c.budget_amount == 1200  # type: ignore[attr-defined]
    assert c.with_budget_currency("JPY").budget == Money(1200, "JPY")  # type: ignore[attr-defined]
    named = parse(FakeLLM([as_json({**GOOD, "budget_amount": 99.5, "budget_currency": "eur"})]))
    assert named.with_budget_currency("JPY").budget == Money(9950, "EUR")  # type: ignore[attr-defined]


def test_a_currency_that_isnt_iso_4217_is_sent_back_for_correction() -> None:
    llm = FakeLLM(
        [
            as_json({**GOOD, "budget_currency": "DOLLARS"}),
            as_json({**GOOD, "budget_currency": "USD"}),
        ]
    )
    assert parse(llm).budget == Money(160_000, "USD")  # type: ignore[attr-defined]
    assert "ISO 4217" in llm.sent[1]["messages"][-1]["content"]
