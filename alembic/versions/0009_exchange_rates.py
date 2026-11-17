"""exchange_rates, and trips.fx_rate_date (DECISIONS.md decision 9).

One row per source, day and currency: units of it per US dollar. Any pair converts through the
dollar. A trip records the date of the rates it converted with.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "exchange_rates",
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("per_usd", sa.Numeric(), nullable=False),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("per_usd > 0", name=op.f("ck_exchange_rates_positive")),
        sa.PrimaryKeyConstraint("source", "rate_date", "currency", name=op.f("pk_exchange_rates")),
    )
    op.add_column("trips", sa.Column("fx_rate_date", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("trips", "fx_rate_date")
    op.drop_table("exchange_rates")
