"""places.description_retrieved_at: when a description's text was fetched from its source.

Set for Wikivoyage text read live for an on-demand city (8b.3), so research keeps its date
(decision 11). NULL for descriptions derived from tags or taken from the offline dump.

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-17
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "places", sa.Column("description_retrieved_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("places", "description_retrieved_at")
