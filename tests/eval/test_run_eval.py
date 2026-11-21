"""The runner, with stand-in arms on the invented city: scoring, refusals, skips, the cost cap and
the written results."""

import json
from dataclasses import dataclass
from pathlib import Path

from eval.arms import ArmOutput, NotBuilt
from eval.dataset import EvalCase
from eval.plan import Plan
from eval.run_eval import markdown_table, run, write
from tests.eval.fake_city import CITY, MON, plan, stop
from tests.eval.test_checker import REFERENCE


def case(cid: str, *, feasible: bool = True, difficulty: str = "easy") -> EvalCase:
    return EvalCase.model_validate(
        {
            "id": cid,
            "difficulty": difficulty,
            "snapshot_date": "2031-01-01",
            "request": "A day out in Testville, please.",
            "trip": {"city": CITY, "budget_cents": 100_000, "start_date": str(MON), "nights": 1},
            "expect_feasible": feasible,
        }
    )


GOOD = plan([stop("Harbour Museum", "10:00", "11:00"), stop("Lantern Park", "11:15", "12:00")])
BAD = plan([stop("Blue Door Cafe", "16:00", "17:00")])  # the cafe has closed


@dataclass
class ScriptedArm:
    """Answers each case id from a script: a Plan, "infeasible", or "boom" (raises)."""

    script: dict[str, Plan | str]
    name: str = "scripted"
    cost: float = 0.01

    def run(self, c: EvalCase) -> ArmOutput:
        answer = self.script[c.id]
        if answer == "boom":
            raise RuntimeError("model fell over")
        if answer == "infeasible":
            return ArmOutput(None, "infeasible", 0.5, self.cost, 100, "can't")
        assert isinstance(answer, Plan)
        return ArmOutput(answer, "basic", 1.0, self.cost, 1000)


class NotYet:
    name = "waypoint"

    def run(self, c: EvalCase) -> ArmOutput:
        raise NotBuilt("needs Phase 7")


CASES = [case("a"), case("b"), case("c"), case("d", feasible=False, difficulty="hard")]
SCRIPT: dict[str, Plan | str] = {"a": GOOD, "b": BAD, "c": "boom", "d": "infeasible"}


def test_scores_each_answer() -> None:
    (summary,) = run([ScriptedArm(SCRIPT)], CASES, REFERENCE, progress=False)
    passed = {r.case_id: r.passed for r in summary.results}
    assert passed == {"a": True, "b": False, "c": False, "d": True}  # d: refusing was right
    data = summary.as_json()
    assert data["pass_rate"] == 0.5
    assert data["pass_rate_by_difficulty"] == {"easy": 0.333, "hard": 1.0}
    assert data["violation_rates"]["hours"] == 0.5  # 1 of the 2 checked plans
    assert data["failed_runs"] == 1
    assert data["infeasible_cases_caught"] == "1 of 1"
    assert data["fallback_rate"] == 0.5  # the two plans came from a "basic" arm


def test_a_plan_for_an_impossible_request_fails() -> None:
    (summary,) = run([ScriptedArm({"d": GOOD})], [CASES[3]], REFERENCE, progress=False)
    assert summary.results[0].passed is False


def test_unbuilt_arms_are_skipped_not_crashed() -> None:
    scripted, pending = run([ScriptedArm(SCRIPT), NotYet()], CASES, REFERENCE, progress=False)
    assert len(scripted.results) == 4
    assert pending.skipped == "needs Phase 7" and pending.results == []


def test_cost_cap_stops_the_run() -> None:
    (summary,) = run(
        [ScriptedArm(SCRIPT, cost=1.0)], CASES, REFERENCE, max_cost_usd=2.0, progress=False
    )
    assert len(summary.results) == 2
    assert summary.skipped is not None and "$2.0 cap" in summary.skipped


def test_writes_results_summary_and_table(tmp_path: Path) -> None:
    summaries = run([ScriptedArm(SCRIPT), NotYet()], CASES, REFERENCE, progress=False)
    write(summaries, tmp_path)
    lines = (tmp_path / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    row = json.loads(lines[1])
    assert row["case"] == "b" and row["violations"][0]["kind"] == "hours"
    table = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| **Final pass rate** | 50% |" in table
    assert "_waypoint: needs Phase 7_" in table
    assert json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))[0]["cases"] == 4


@dataclass
class LadderArm:
    """Plans every case, reporting the given fallbacks for each."""

    fallbacks: dict[str, tuple[str, ...]]
    name: str = "ladder"

    def run(self, c: EvalCase) -> ArmOutput:
        fallbacks = self.fallbacks[c.id]
        return ArmOutput(GOOD, "degraded" if fallbacks else "full", 1.0, fallbacks=fallbacks)


def test_fallback_rate_by_stage(tmp_path: Path) -> None:
    arm = LadderArm({"a": (), "b": ("agent",), "c": ("agent", "routing"), "d": ()})
    summaries = run([arm], CASES, REFERENCE, progress=False)
    data = summaries[0].as_json()
    assert data["fallback_rate_by_stage"] == {"agent": 0.5, "routing": 0.25}
    assert data["fallback_rate"] == 0.5
    write(summaries, tmp_path)
    table = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| Fallbacks by stage | agent 50%, routing 25% |" in table
    row = json.loads((tmp_path / "results.jsonl").read_text(encoding="utf-8").splitlines()[2])
    assert row["fallbacks"] == ["agent", "routing"]


def test_table_with_nothing_run() -> None:
    assert markdown_table([{"arm": "waypoint", "cases": 0, "skipped": "needs Phase 7"}]) == (
        "\n_waypoint: needs Phase 7_\n"
    )


def test_results_are_written_as_cases_finish_and_a_time_cap_stops_the_run(tmp_path: Path) -> None:
    (summary,) = run(
        [ScriptedArm(SCRIPT)], CASES, REFERENCE, max_seconds=0, out_dir=tmp_path, progress=False
    )
    assert summary.results == [] and summary.skipped == "stopped: ran 0 minutes"
    (summary,) = run([ScriptedArm(SCRIPT)], CASES[:2], REFERENCE, out_dir=tmp_path, progress=False)
    lines = (tmp_path / "results.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["case"] for line in lines] == [c.id for c in CASES[:2]]
