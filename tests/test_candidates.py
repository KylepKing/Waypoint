from datetime import date, time

from backend.retrieval.candidates import NEUTRAL_VALUE, TripRequestParts, _values
from backend.retrieval.queries import PlaceHit


def hit(pid: str, similarity: float | None) -> PlaceHit:
    return PlaceHit(pid, pid, "venue", 0, 0, similarity, None, None, 60, 90, None)


def test_values_scale_similarity_within_the_set() -> None:
    values = _values([hit("a", 0.62), hit("b", 0.50), hit("c", 0.44), hit("d", None)])
    assert values == {"a": 100, "b": 33, "c": 0, "d": NEUTRAL_VALUE}


def test_values_when_every_score_is_equal() -> None:
    assert _values([hit("a", 0.5), hit("b", 0.5)]) == {"a": 100, "b": 100}


def test_trip_spec_from_request_parts() -> None:
    parts = TripRequestParts(
        dates=(date(2031, 1, 1),), day_start=time(8, 30), day_end=time(20), budget_cents=5000
    )
    spec = parts.trip_spec()
    assert (spec.day_start, spec.day_end, spec.budget_cents) == (510, 1200, 5000)
