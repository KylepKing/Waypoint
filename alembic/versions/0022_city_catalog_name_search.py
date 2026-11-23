"""Name-prefix indexes on city_catalog, now that it holds GeoNames' cities1000 (about 170,000
places, five times cities15000), so searching it by name stays an index lookup.

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_city_catalog_name_prefix",
        "city_catalog",
        [sa.text("lower(name) text_pattern_ops")],
    )
    op.create_index(
        "ix_city_catalog_ascii_name_prefix",
        "city_catalog",
        [sa.text("lower(ascii_name) text_pattern_ops")],
    )


def downgrade() -> None:
    op.drop_index("ix_city_catalog_ascii_name_prefix", table_name="city_catalog")
    op.drop_index("ix_city_catalog_name_prefix", table_name="city_catalog")
