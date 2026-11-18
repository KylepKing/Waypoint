"""Hours looked up for places OSM has none for (8b.5).

- opening_hours.source ('osm' | 'verification') and verification_id: corroborated hours a live
  lookup found are kept as the place's own weekly hours, with the finding behind them, so the next
  trip doesn't pay for them again (decision 11). A city rebuild replaces only the 'osm' rows.
- places.hours_checked_at: when a lookup last ran for a place with no hours, found or not, so a
  place nothing could be found for isn't looked up again on every trip.
- trip_stops.flag gains 'hours_unconfirmed': planned at typical hours for its kind of place, since
  no hours could be found (user decision, 2026-11-17).

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-17
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FLAGS_BEFORE = ("may_be_closed", "hours_may_have_changed")
FLAGS_AFTER = (*FLAGS_BEFORE, "hours_unconfirmed")


def _flags(flags: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_trip_stops_flag"), "trip_stops", type_="check")
    listed = ", ".join(f"'{f}'" for f in flags)
    op.create_check_constraint(
        op.f("ck_trip_stops_flag"), "trip_stops", f"flag IS NULL OR flag IN ({listed})"
    )


def upgrade() -> None:
    op.add_column(
        "opening_hours", sa.Column("source", sa.Text(), server_default="osm", nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_opening_hours_source"), "opening_hours", "source IN ('osm', 'verification')"
    )
    op.add_column("opening_hours", sa.Column("verification_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_opening_hours_verification_id_verifications"),
        "opening_hours",
        "verifications",
        ["verification_id"],
        ["id"],
    )
    op.add_column(
        "places", sa.Column("hours_checked_at", sa.DateTime(timezone=True), nullable=True)
    )
    _flags(FLAGS_AFTER)


def downgrade() -> None:
    op.execute("UPDATE trip_stops SET flag = NULL WHERE flag = 'hours_unconfirmed'")
    _flags(FLAGS_BEFORE)
    op.drop_column("places", "hours_checked_at")
    op.drop_constraint(
        op.f("fk_opening_hours_verification_id_verifications"), "opening_hours", type_="foreignkey"
    )
    op.drop_column("opening_hours", "verification_id")
    op.execute("DELETE FROM opening_hours WHERE source <> 'osm'")
    op.drop_constraint(op.f("ck_opening_hours_source"), "opening_hours", type_="check")
    op.drop_column("opening_hours", "source")
