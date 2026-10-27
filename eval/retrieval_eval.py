"""Search quality against a hand-labeled relevance set (spec: Phase 5 done-when).

    python -m eval.retrieval_eval                    # every city with a set
    python -m eval.retrieval_eval --fail-under 0.6   # exit 1 if mean nDCG@10 falls below

A set is eval/relevance/<city>.json: queries as the agent would issue them (text, categories,
aspect floors), each with graded labels by place name: 2 = clearly what the query asks for,
1 = a reasonable answer, unlabeled = not. A name labels every place of that name, so a chain's
branches share a grade. Any city works; it needs only a set and loaded data.

Per query and on average: precision@5 (share of the top 5 that are relevant), nDCG@10 (graded,
rewarding the best answers near the top), recall@15 (share of the labeled answers found), and
duplicates@10 (repeats of one name in the top 10, e.g. a chain's branches crowding out variety).
Labels naming no place, or only places the search can't return (no opening hours), are reported:
they cap recall for reasons search can't fix.
"""

import argparse
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from backend.names import normalize_name
from backend.retrieval.queries import PlaceHit, PlaceQuery

SETS = Path(__file__).resolve().parent / "relevance"
DEPTH = 15  # how many results each query fetches; the deepest cutoff used


class LabeledQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    categories: list[str] = []
    min_aspects: dict[str, float] = {}
    relevant: dict[str, int] = Field(min_length=1)  # place name -> grade 1 or 2

    def place_query(self, city: str) -> PlaceQuery:
        return PlaceQuery(
            city=city,
            text=self.text,
            categories=tuple(self.categories),
            min_aspects=tuple(self.min_aspects.items()),
            limit=DEPTH,
        )


class RelevanceSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    city: str
    snapshot_date: date
    labeled_by: str
    notes: str = ""
    queries: list[LabeledQuery]


@dataclass(frozen=True)
class QueryScore:
    query: str
    precision_at_5: float
    ndcg_at_10: float
    recall_at_15: float
    duplicates_at_10: int
    misses: tuple[str, ...]  # top-5 results with no label, for reading the failures


def load(root: Path = SETS) -> list[RelevanceSet]:
    return [
        RelevanceSet.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(root.glob("*.json"))
    ]


def score(query: LabeledQuery, hits: Sequence[PlaceHit]) -> QueryScore:
    grades = {normalize_name(n): g for n, g in query.relevant.items()}
    gains = [grades.get(normalize_name(h.name), 0) for h in hits]
    top10 = [normalize_name(h.name) for h in hits[:10]]
    found = {normalize_name(h.name) for h, g in zip(hits[:15], gains[:15], strict=False) if g}
    return QueryScore(
        query=query.id,
        precision_at_5=sum(g > 0 for g in gains[:5]) / 5,
        ndcg_at_10=ndcg(gains[:10], sorted(grades.values(), reverse=True)[:10]),
        recall_at_15=len(found) / len(grades),
        duplicates_at_10=len(top10) - len(set(top10)),
        misses=tuple(h.name for h, g in zip(hits[:5], gains[:5], strict=False) if not g),
    )


def ndcg(gains: Sequence[int], ideal: Sequence[int]) -> float:
    def dcg(values: Sequence[int]) -> float:
        return float(sum((2**g - 1) / math.log2(i + 2) for i, g in enumerate(values)))

    best = dcg(ideal)
    return dcg(gains) / best if best else 0.0


def unreachable_labels(relevance: RelevanceSet, conn: Any) -> list[str]:
    """Labeled names that match no place, or only places without opening hours (which search
    leaves out, hotels apart)."""
    rows = conn.execute(
        "SELECT p.name, p.category = 'hotel'"
        " OR EXISTS (SELECT 1 FROM opening_hours h WHERE h.place_id = p.id)"
        " FROM places p JOIN cities c ON c.id = p.city_id WHERE c.slug = %s",
        (relevance.city,),
    ).fetchall()
    reachable: dict[str, bool] = {}
    for name, ok in rows:
        key = normalize_name(name)
        reachable[key] = reachable.get(key, False) or ok
    problems = []
    for q in relevance.queries:
        for name in q.relevant:
            key = normalize_name(name)
            if key not in reachable:
                problems.append(f"{q.id}: {name!r} matches no place")
            elif not reachable[key]:
                problems.append(f"{q.id}: {name!r} has no opening hours, so search can't return it")
    return problems


def table(scores: Sequence[QueryScore]) -> str:
    lines = [
        "| Query | P@5 | nDCG@10 | Recall@15 | Dupes@10 | Unlabeled in top 5 |",
        "|---|---|---|---|---|---|",
    ]
    for s in scores:
        lines.append(
            f"| {s.query} | {s.precision_at_5:.2f} | {s.ndcg_at_10:.2f} | {s.recall_at_15:.2f}"
            f" | {s.duplicates_at_10} | {', '.join(s.misses) or '-'} |"
        )
    n = len(scores)
    if n:
        lines.append(
            f"| **mean** | **{sum(s.precision_at_5 for s in scores) / n:.2f}**"
            f" | **{mean_ndcg(scores):.2f}** | **{sum(s.recall_at_15 for s in scores) / n:.2f}**"
            f" | {sum(s.duplicates_at_10 for s in scores)} | |"
        )
    return "\n".join(lines)


def mean_ndcg(scores: Sequence[QueryScore]) -> float:
    return sum(s.ndcg_at_10 for s in scores) / len(scores) if scores else 0.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--city", help="only this city's set")
    parser.add_argument("--fail-under", type=float, help="exit 1 if mean nDCG@10 is below this")
    parser.add_argument("--json", type=Path, help="also write per-query scores here")
    args = parser.parse_args(argv)

    import psycopg

    from backend.db.session import sync_database_url
    from backend.retrieval.queries import local_embedder
    from backend.retrieval.repository import PlaceRepository

    sets = [s for s in load() if args.city is None or s.city == args.city]
    all_scores: list[QueryScore] = []
    with psycopg.connect(sync_database_url()) as conn:
        repo = PlaceRepository(conn, local_embedder())
        for relevance in sets:
            row = conn.execute(
                "SELECT snapshot_date FROM cities WHERE slug = %s", (relevance.city,)
            ).fetchone()
            if row is None:
                print(f"{relevance.city}: not loaded, skipped")
                continue
            if row[0] != relevance.snapshot_date:
                print(f"{relevance.city}: labeled on {relevance.snapshot_date}, data is {row[0]}")
            scores = [
                score(q, repo.search(q.place_query(relevance.city))) for q in relevance.queries
            ]
            all_scores += scores
            print(
                f"\n## {relevance.city} ({len(scores)} queries,"
                f" labeled by {relevance.labeled_by})\n"
            )
            print(table(scores))
            problems = unreachable_labels(relevance, conn)
            if problems:
                print(f"\n{len(problems)} labels search can't reach:")
                for p in problems:
                    print(f"  {p}")
    if args.json:
        args.json.write_text(
            json.dumps([s.__dict__ for s in all_scores], indent=2), encoding="utf-8"
        )
    if args.fail_under is not None and mean_ndcg(all_scores) < args.fail_under:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
