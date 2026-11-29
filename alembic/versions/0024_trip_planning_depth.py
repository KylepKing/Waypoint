"""A trip's planning depth (standard or thorough, the traveler's choice) and the quick answers
offered with a preferences question (decision 13, finding 1).

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trips", sa.Column("use_agent", sa.Boolean(), server_default="false", nullable=False)
    )
    op.add_column(
        "trips",
        sa.Column("question_options", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("trips", "question_options")
    op.drop_column("trips", "use_agent")
