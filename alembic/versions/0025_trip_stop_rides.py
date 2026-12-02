"""How the traveler reaches each stop: on foot or by a ride, and for a walk over 15 minutes the
ride estimate offered instead (decision 13: pace, nightlife and rides).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trip_stops",
        sa.Column("travel_mode", sa.Text(), server_default="walk", nullable=False),
    )
    op.add_column("trip_stops", sa.Column("ride_minutes", sa.Integer(), nullable=True))
    op.add_column("trip_stops", sa.Column("ride_price_usd_minor", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("trip_stops", "ride_price_usd_minor")
    op.drop_column("trip_stops", "ride_minutes")
    op.drop_column("trip_stops", "travel_mode")
