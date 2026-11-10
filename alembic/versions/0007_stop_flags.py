"""trip_stops.flag and flag_sources: what live verification warns about a stop.

A flag is a code (may_be_closed, hours_may_have_changed), worded by the interface in the
traveler's language, with the URLs of the sources behind it.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trip_stops", sa.Column("flag", sa.Text(), nullable=True))
    op.add_column(
        "trip_stops",
        sa.Column(
            "flag_sources",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_trip_stops_flag"),
        "trip_stops",
        "flag IS NULL OR flag IN ('may_be_closed', 'hours_may_have_changed')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_trip_stops_flag"), "trip_stops", type_="check")
    op.drop_column("trip_stops", "flag_sources")
    op.drop_column("trip_stops", "flag")
