"""Enable the Postgres extensions every later migration relies on.

vector   -> pgvector, for place embeddings (decision 2: vector(768))
postgis  -> geography columns and GiST spatial indexes
pgcrypto -> gen_random_uuid() for primary keys

Revision ID: 0001
Revises:
Create Date: 2026-10-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS pgcrypto")
    op.execute("DROP EXTENSION IF EXISTS postgis")
    op.execute("DROP EXTENSION IF EXISTS vector")
