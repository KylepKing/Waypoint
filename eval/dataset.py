"""The evaluation dataset: one JSON file per trip request, under eval/dataset/<city>/.

    python -m eval.dataset validate            # every case, against the database

A case pairs what a person would type (`request`) with what it means (`trip`, the structured
constraints the checker holds a plan to), and pins the data snapshot it was written against, so a
re-ingest can't silently change what a case tests. Any city works: a case names its city by slug,
and validation checks that city is loaded at that snapshot.

Difficulty follows the spec:

    easy    a budget, and nothing else asked of the plan
    medium  a budget plus one preference
    hard    a budget, three or more preferences, and at least one must-include place

`expect_feasible: false` marks a request that can't be satisfied as asked; the right answer is to
say so and name what broke, not to produce a plan anyway.
"""

import argparse
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, Literal

import psycopg
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from eval.plan import TripRequest
from eval.reference import DbReference

DATASET = Path(__file__).resolve().parent / "dataset"

Difficulty = Literal["easy", "medium", "hard"]


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    difficulty: Difficulty
    snapshot_date: date  # the city data this case was written against
    request: str = Field(min_length=10)  # what the user types
    trip: TripRequest  # what it means: the constraints a plan is checked against
    interests: list[str] = []  # the soft preferences in the request, for the planner
    expect_feasible: bool = True
    # What a correct answer is: a plan (the default), or stopping to ask (several cities with no
    # split, a city that can't be told apart), or suggesting cities for open slots (decision 13).
    expect: Literal["plan", "clarify", "suggest"] = "plan"
    notes: str = ""


def load(root: Path = DATASET) -> list[EvalCase]:
    """Every case under `root`, sorted by id. Raises on a malformed file or a duplicate id."""
    cases: list[EvalCase] = []
    for path in sorted(root.rglob("*.json")):
        try:
            cases.append(EvalCase.model_validate_json(path.read_text(encoding="utf-8")))
        except ValidationError as exc:
            raise ValueError(f"{path}: {exc}") from exc
    duplicates = [i for i, n in Counter(c.id for c in cases).items() if n > 1]
    if duplicates:
        raise ValueError(f"duplicate case ids: {', '.join(sorted(duplicates))}")
    return sorted(cases, key=lambda c: c.id)


def structural_problems(case: EvalCase) -> list[str]:
    """Problems visible without a database: does the case match its difficulty and make sense."""
    problems = []
    trip = case.trip
    if trip.budget_cents is None:
        problems.append("every difficulty includes a budget")
    if trip.start_date is None or trip.nights is None:
        problems.append("a case needs start_date and nights, so plans can be held to its dates")
    preferences = len(case.interests)
    if case.difficulty == "easy" and (preferences or trip.must_include or trip.must_avoid):
        problems.append("easy cases ask for nothing beyond a budget")
    if case.difficulty == "medium" and preferences != 1:
        problems.append("medium cases have exactly one preference")
    if case.difficulty == "hard" and (preferences < 3 or not trip.must_include):
        problems.append("hard cases have 3+ preferences and at least one must-include place")
    if trip.start_date is not None and trip.start_date < case.snapshot_date:
        problems.append("the trip starts before the data snapshot it is pinned to")
    if trip.legs:
        if trip.legs[0].city != trip.city:
            problems.append("a multi-city case's city is its first leg's")
        if trip.nights is not None and sum(leg.nights for leg in trip.legs) != trip.nights:
            problems.append("the legs' nights must add up to the trip's")
    return problems


def database_problems(case: EvalCase, conn: psycopg.Connection[Any]) -> list[str]:
    """Problems only the database can show: is every city loaded at this snapshot, and does every
    place the case names exist in one of them (unambiguously)."""
    problems = []
    for city in case.trip.cities:
        row = conn.execute("SELECT snapshot_date FROM cities WHERE slug = %s", (city,)).fetchone()
        if row is None:
            return [f"city {city!r} is not loaded"]
        if row[0] != case.snapshot_date:
            problems.append(
                f"{city}: pinned to snapshot {case.snapshot_date}, database has {row[0]}"
            )
    reference = DbReference(conn, fill_travel_times=False)
    for name in [*case.trip.must_include, *case.trip.must_avoid]:
        found = [p for city in case.trip.cities for p in reference.places_named(city, name)]
        if not found:
            problems.append(f"names {name!r}, which isn't in {', '.join(case.trip.cities)}")
        elif len(found) > 1:
            problems.append(f"{name!r} matches {len(found)} places; use the exact name")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluation dataset tools")
    parser.add_argument("command", choices=["validate", "summary"])
    parser.add_argument("--offline", action="store_true", help="skip the database checks")
    args = parser.parse_args(argv)

    cases = load()
    if args.command == "summary":
        by = Counter((c.trip.city, c.difficulty) for c in cases)
        print(json.dumps({f"{city}/{d}": n for (city, d), n in sorted(by.items())}, indent=2))
        return 0

    problems = {c.id: structural_problems(c) for c in cases}
    if not args.offline:
        from backend.db.session import sync_database_url

        with psycopg.connect(sync_database_url()) as conn:
            for case in cases:
                problems[case.id] += database_problems(case, conn)
    bad = {cid: p for cid, p in problems.items() if p}
    for cid, found in bad.items():
        for problem in found:
            print(f"{cid}: {problem}")
    print(f"{len(cases)} cases, {len(bad)} with problems")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
