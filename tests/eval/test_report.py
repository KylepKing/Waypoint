from pathlib import Path

from eval.report import slots, write_report
from eval.run_eval import markdown_table


def summary(arm: str, pass_rate: float, cost: float) -> dict[str, object]:
    return {
        "arm": arm,
        "cases": 4,
        "pass_rate": pass_rate,
        "pass_rate_by_difficulty": {"easy": pass_rate},
        "violation_rates": {
            k: 0.25 for k in ("hallucinated", "hours", "travel", "budget", "constraint")
        },
        "hallucinated_places": 1,
        "mean_daily_travel_minutes": 80.0,
        "latency_p50_seconds": 12.0,
        "latency_p95_seconds": 20.0,
        "mean_cost_usd": cost,
        "total_cost_usd": cost * 4,
        "mean_tokens": 1000,
        "fallback_rate": 0.0,
        "fallback_rate_by_stage": {},
        "failed_runs": 0,
        "infeasible_cases_caught": "-",
        "mean_unverified_per_plan": 1.0,
    }


def test_a_run_gets_charts_with_values_and_the_table(tmp_path: Path) -> None:
    import json

    data = [summary("waypoint", 0.75, 0.12), summary("baseline", 0.25, 0.03)]
    (tmp_path / "summary.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "summary.md").write_text(markdown_table(data), encoding="utf-8")
    page = write_report(tmp_path).read_text(encoding="utf-8")
    assert page.count("<svg") == 4
    assert ">75%<" in page and ">$0.120<" in page  # values printed on the bars
    assert "<table>" in page and "Final pass rate" in page  # the table view
    # An arm's color slot is fixed, whichever arms ran.
    assert slots(["waypoint", "baseline"]) == {"waypoint": 2, "baseline": 0}
    assert slots(["replay:mine"]) == {"replay:mine": 3}
