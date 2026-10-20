import json
from pathlib import Path

import pytest

from eval.dataset import EvalCase, load, structural_problems


def test_the_shipped_dataset_loads_and_every_case_fits_its_difficulty() -> None:
    cases = load()
    assert len(cases) >= 30
    assert {c.difficulty for c in cases} == {"easy", "medium", "hard"}
    for case in cases:
        assert structural_problems(case) == [], case.id
    assert any(not c.expect_feasible for c in cases), "some cases must test honest refusal"


def case_json(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "x",
        "difficulty": "easy",
        "snapshot_date": "2031-01-01",
        "request": "Two nights somewhere nice, $500.",
        "trip": {
            "city": "anywhere",
            "budget_cents": 50000,
            "start_date": "2031-02-01",
            "nights": 2,
        },
    }
    return {**base, **overrides}


def write(root: Path, name: str, data: dict[str, object]) -> None:
    (root / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def test_any_city_folder_is_picked_up(tmp_path: Path) -> None:
    (tmp_path / "some-city").mkdir()
    write(tmp_path / "some-city", "x", case_json())
    assert [c.trip.city for c in load(tmp_path)] == ["anywhere"]


def test_unknown_fields_and_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    write(tmp_path, "a", {**case_json(), "budget": 5})
    with pytest.raises(ValueError, match=r"a\.json"):
        load(tmp_path)
    (tmp_path / "a.json").unlink()
    write(tmp_path, "b", case_json())
    write(tmp_path, "c", case_json())
    with pytest.raises(ValueError, match="duplicate case ids: x"):
        load(tmp_path)


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"interests": ["jazz"]}, "easy cases ask for nothing beyond a budget"),
        ({"difficulty": "medium"}, "medium cases have exactly one preference"),
        (
            {"difficulty": "hard", "interests": ["a", "b", "c"]},
            "hard cases have 3+ preferences and at least one must-include place",
        ),
        (
            {"trip": {"city": "anywhere", "start_date": "2031-02-01", "nights": 2}},
            "every difficulty includes a budget",
        ),
        (
            {
                "trip": {
                    "city": "anywhere",
                    "budget_cents": 1,
                    "start_date": "2030-01-01",
                    "nights": 1,
                }
            },
            "the trip starts before the data snapshot it is pinned to",
        ),
    ],
)
def test_structural_rules(overrides: dict[str, object], problem: str) -> None:
    case = EvalCase.model_validate(case_json(**overrides))
    assert problem in structural_problems(case)
