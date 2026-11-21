"""The baseline_rag arm against a real database: the model is offered retrieved places with their
hours on the trip's dates, and its plan carries their ids. Scripted model; no real calls."""

import json
from dataclasses import dataclass
from typing import Any

import psycopg

from eval.arms import BaselineRagArm
from eval.dataset import EvalCase
from tests.integration.test_place_repository import TopicEmbedder
from tests.integration.test_solver_input import THU, WED

CASE = EvalCase.model_validate(
    {
        "id": "rag1",
        "difficulty": "easy",
        "snapshot_date": "2031-06-01",
        "request": "Two days of jazz, history and food in Lakeside",
        "trip": {"city": "lakeside", "start_date": str(WED), "nights": 2},
    }
)


@dataclass
class Reply:
    content: str | None
    cost_usd: float = 0.01
    tokens: int = 900
    error: str | None = None


def test_the_model_plans_from_retrieved_places_and_their_hours(
    conn: psycopg.Connection[Any], city: dict[str, str]
) -> None:
    from backend.retrieval.repository import PlaceRepository

    sent: list[str] = []

    def chat(model: str, request: Any) -> Reply:
        sent.append(request.body["messages"][1]["content"])
        club, inn = city["Blue Note Cellar"], city["Lakeside Inn"]
        plan = {
            "status": "planned",
            "reason": "",
            "hotel": {"name": "Lakeside Inn", "place_id": inn, "cost_cents_per_night": None},
            "days": [
                {"date": str(WED), "stops": [{"name": "Blue Note Cellar", "place_id": club,
                 "arrival": "20:00", "departure": "21:30", "cost_cents": None}]},
                {"date": str(THU), "stops": []},
            ],
        }  # fmt: skip
        return Reply(json.dumps(plan))

    arm = BaselineRagArm(repo=lambda: PlaceRepository(conn, TopicEmbedder()), chat=chat, model="m")
    output = arm.run(CASE)

    (offered,) = sent
    assert f"{city['Blue Note Cellar']} | Blue Note Cellar | venue" in offered
    # The museum is closed on Thursday by a dated exception: the model is told so.
    assert f"{WED} 09:00-23:00; {THU} closed" in offered
    assert "Lakeside Inn | hotel" in offered
    assert output.mode == "basic" and output.plan is not None
    assert str(output.plan.days[0].stops[0].place_id) == city["Blue Note Cellar"]
    assert (output.cost_usd, output.tokens) == (0.01, 900)
