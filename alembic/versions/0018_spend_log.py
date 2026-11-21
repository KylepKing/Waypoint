"""spend_log: paid calls that don't belong to a trip (decision 12, part 3).

Trips already record every model call in llm_calls. This adds the rest: evaluation runs (per case)
and description rewrites in city builds (per city), so the portal's costs cover the whole project.

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "spend_log",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("service", sa.Text(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(12, 6, asdecimal=False), nullable=False),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_spend_log")),
    )
    op.create_index(op.f("ix_spend_log_at"), "spend_log", ["at"])


def downgrade() -> None:
    op.drop_index(op.f("ix_spend_log_at"), table_name="spend_log")
    op.drop_table("spend_log")
