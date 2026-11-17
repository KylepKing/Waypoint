"""The checker against real Postgres through DbReference, on an invented city.

Covers what the in-memory tests can't: the SQL that loads places, hours and exceptions per city,
name lookup over that, cached travel times, and that another city's places stay out of scope.
"""

from datetime import date
from typing import Any

import psycopg

from eval.checker import check
from eval.plan import Plan, PlannedDay, PlannedStop, TripRequest
from eval.reference import DbReference
from tests.eval.fake_city import t

DAY = date(2031, 6, 2)  # a Monday


def add_city(cur: psycopg.Cursor[Any], slug: str) -> object:
    row = cur.execute(
        "INSERT INTO cities (slug, name, country, timezone, currency, snapshot_date)"
        " VALUES (%s, %s, 'XX', 'UTC', 'USD', '2031-01-01') RETURNING id",
        (slug, slug.title()),
    ).fetchone()
    assert row is not None
    return row[0]


def add_place(
    cur: psycopg.Cursor[Any], city: object, name: str, price: int | None = None
) -> object:
    row = cur.execute(
        "INSERT INTO places (city_id, osm_id, name, category, location, price_minor)"
        " VALUES (%s, %s, %s, 'attraction', 'SRID=4326;POINT(0 0)', %s) RETURNING id",
        (city, f"node/{name}", name, price),
    ).fetchone()
    assert row is not None
    return row[0]


def test_db_reference_end_to_end(conn: psycopg.Connection[Any]) -> None:
    with conn.cursor() as cur:
        city = add_city(cur, "elsewhereton")
        other = add_city(cur, "faraway")
        museum = add_place(cur, city, "Clocktower Museum", price=1000)
        garden = add_place(cur, city, "Glasshouse Garden")
        add_place(cur, other, "Far Away Fort")
        for pid in (museum, garden):
            for weekday in range(7):
                cur.execute(
                    "INSERT INTO opening_hours (place_id, weekday, opens, closes)"
                    " VALUES (%s, %s, '09:00', '17:00')",
                    (pid, weekday),
                )
        cur.execute(
            "INSERT INTO opening_hours_exceptions (place_id, exception_date, is_closed, source)"
            " VALUES (%s, %s, true, 'manual')",
            (garden, DAY),
        )
        cur.execute(
            "INSERT INTO travel_times (origin_id, dest_id, mode, seconds)"
            " VALUES (%s, %s, 'walk', 600), (%s, %s, 'walk', 600)",
            (museum, garden, garden, museum),
        )

    reference = DbReference(conn, fill_travel_times=False)
    request = TripRequest(city="elsewhereton", budget_cents=900)
    plan = Plan(
        days=[
            PlannedDay(
                date=DAY,
                stops=[
                    PlannedStop(name="clocktower museum", arrival=t("10:00"), departure=t("11:00")),
                    PlannedStop(name="Glasshouse Garden", arrival=t("11:05"), departure=t("12:00")),
                    PlannedStop(name="Far Away Fort", arrival=t("13:00"), departure=t("14:00")),
                ],
            )
        ]
    )
    report = check(plan, request, reference)
    assert report.counts() == {
        "hallucinated": 1,
        "hours": 1,
        "travel": 1,
        "budget": 1,
        "constraint": 0,
    }
    kinds = {(v.kind, v.stop) for v in report.violations}
    assert ("hallucinated", "Far Away Fort") in kinds  # exists, but in another city
    assert ("hours", "Glasshouse Garden") in kinds  # closed by the dated exception
    assert ("travel", "Glasshouse Garden") in kinds  # 5 minutes for a 10-minute walk
