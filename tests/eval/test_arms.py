import json
from datetime import date, time
from pathlib import Path

import pytest

from eval.arms import (
    BASELINE_SCHEMA,
    NotBuilt,
    ReplayArm,
    WaypointArm,
    arm_named,
    baseline_user_message,
    parse_baseline,
)
from eval.dataset import EvalCase

CASE = EvalCase.model_validate(
    {
        "id": "c1",
        "difficulty": "easy",
        "snapshot_date": "2031-01-01",
        "request": "Two nights in the old town, $500.",
        "trip": {
            "city": "old-town",
            "budget_cents": 50000,
            "start_date": "2031-02-01",
            "nights": 2,
        },
    }
)


def test_baseline_is_told_the_city_and_dates_and_nothing_else() -> None:
    message = baseline_user_message(CASE)
    assert message.startswith("Two nights in the old town, $500.")
    assert "City: Old Town. Plan these dates: 2031-02-01, 2031-02-02." in message


def test_baseline_output_becomes_a_plan() -> None:
    raw = {
        "status": "planned",
        "reason": "",
        "hotel": {"name": "Harbour Inn", "cost_cents_per_night": 12000},
        "days": [
            {
                "date": "2031-02-01",
                "stops": [
                    {
                        "name": "Clock Museum",
                        "arrival": "9:30",
                        "departure": "24:00",
                        "cost_cents": None,
                    }
                ],
            }
        ],
    }
    plan, reason = parse_baseline(raw)
    assert reason is None and plan is not None
    assert plan.hotel is not None and plan.hotel.cost_cents_per_night == 12000
    (stop,) = plan.days[0].stops
    assert (plan.days[0].date, stop.arrival, stop.departure) == (
        date(2031, 2, 1),
        time(9, 30),
        time(0),
    )


def test_baseline_can_decline() -> None:
    raw: dict[str, object] = {
        "status": "infeasible",
        "reason": "closed that day",
        "hotel": None,
        "days": [],
    }
    assert parse_baseline(raw) == (None, "closed that day")


def test_baseline_schema_is_strict_everywhere() -> None:
    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object" or "object" in (node.get("type") or []):
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)

    walk(BASELINE_SCHEMA)


def test_replay_scores_saved_plans(tmp_path: Path) -> None:
    (tmp_path / "c1.json").write_text(
        json.dumps({"days": [{"date": "2031-02-01", "stops": []}]}), encoding="utf-8"
    )
    output = ReplayArm(tmp_path).run(CASE)
    assert output.mode == "full" and output.plan is not None
    (tmp_path / "c1.json").write_text(json.dumps({"infeasible": "no"}), encoding="utf-8")
    assert ReplayArm(tmp_path).run(CASE).mode == "infeasible"
    (tmp_path / "c1.json").unlink()
    assert ReplayArm(tmp_path).run(CASE).mode == "failed"


def test_arms_that_need_later_phases_say_so() -> None:
    with pytest.raises(NotBuilt, match="Phase"):
        arm_named("baseline_rag").run(CASE)
    assert isinstance(arm_named("waypoint"), WaypointArm)
    with pytest.raises(ValueError, match="unknown arm"):
        arm_named("oracle")
