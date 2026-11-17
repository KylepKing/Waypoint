"""trips.walking_times: whether a plan's walking times are real or estimated (decision 8).

Estimated when OSRM was down, or when the city was built on demand and has no walking graph. NULL
for trips without a solved plan, including those planned before this column.

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-17
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trips", sa.Column("walking_times", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_trips_walking_times"),
        "trips",
        "walking_times IS NULL OR walking_times IN ('real', 'estimated')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_trips_walking_times"), "trips", type_="check")
    op.drop_column("trips", "walking_times")
