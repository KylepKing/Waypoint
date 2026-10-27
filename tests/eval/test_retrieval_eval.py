import math

import pytest

from backend.retrieval.queries import PlaceHit
from eval.retrieval_eval import LabeledQuery, load, ndcg, score


def hits(*names: str) -> list[PlaceHit]:
    return [PlaceHit(n, n, "venue", 0, 0, 0.5, None, None, 60, 90, None) for n in names]


QUERY = LabeledQuery(
    id="q", text="live jazz", relevant={"Blue Note": 2, "Cellar Club": 1, "Horn Bar": 2}
)


def test_perfect_ranking() -> None:
    s = score(QUERY, hits("Blue Note", "Horn Bar", "Cellar Club", "Pizza Place", "Gym"))
    assert (s.precision_at_5, s.recall_at_15, s.duplicates_at_10) == (0.6, 1.0, 0)
    assert s.ndcg_at_10 == pytest.approx(1.0)
    assert s.misses == ("Pizza Place", "Gym")


def test_good_answers_low_in_the_list_score_less() -> None:
    late = score(QUERY, hits("Gym", "Pizza Place", "Cellar Club", "Horn Bar", "Blue Note"))
    assert late.precision_at_5 == 0.6
    assert late.ndcg_at_10 < 0.7


def test_names_match_loosely_and_branches_count_as_duplicates() -> None:
    s = score(QUERY, hits("the blue note", "Blue Note", "BLUE NOTE"))
    assert s.duplicates_at_10 == 2
    assert s.recall_at_15 == pytest.approx(1 / 3)


def test_ndcg() -> None:
    assert ndcg([2, 1], [2, 1]) == 1.0
    assert ndcg([0, 2], [2]) == pytest.approx((3 / math.log2(3)) / 3)
    assert ndcg([0], []) == 0.0


def test_shipped_sets_are_well_formed() -> None:
    sets = load()
    assert sets, "at least one relevance set ships"
    for relevance in sets:
        ids = [q.id for q in relevance.queries]
        assert len(ids) == len(set(ids)), relevance.city
        for q in relevance.queries:
            assert set(q.relevant.values()) <= {1, 2}, q.id
            assert q.categories, f"{q.id}: queries should name categories, as the agent would"
