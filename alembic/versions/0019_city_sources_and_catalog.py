"""City entries as data, and a world city catalog (decision 12, part 4).

- city_sources: what the curated loaders need to build a city (its extract, boundary, timezone,
  holidays, Wikivoyage article). Replaces adding an entry to backend/pipeline/cities.py, so a new
  city never needs a pull request. The boundary is an OSM relation id where known.
- city_catalog: GeoNames' cities with 15,000+ people (CC BY 4.0), searched by the dev portal.

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-21
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "city_sources",
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("extract", sa.Text(), nullable=False),
        sa.Column("extract_url", sa.Text(), nullable=False),
        sa.Column("boundary_osm_id", sa.BigInteger(), nullable=True),
        sa.Column("boundary_name", sa.Text(), nullable=False),
        sa.Column("boundary_admin_level", sa.Text(), nullable=False),
        sa.Column("holiday_subdivision", sa.Text(), nullable=True),
        sa.Column("wikivoyage_page", sa.Text(), nullable=True),
        sa.Column("geonames_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("slug", name=op.f("pk_city_sources")),
    )
    op.create_table(
        "city_catalog",
        sa.Column("geonames_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("ascii_name", sa.Text(), nullable=False),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("admin1", sa.Text(), nullable=True),
        sa.Column("region", sa.Text(), nullable=True),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lon", sa.Float(), nullable=False),
        sa.Column("population", sa.BigInteger(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("geonames_id", name=op.f("pk_city_catalog")),
    )
    op.create_index(op.f("ix_city_catalog_country"), "city_catalog", ["country"])


def downgrade() -> None:
    op.drop_index(op.f("ix_city_catalog_country"), table_name="city_catalog")
    op.drop_table("city_catalog")
    op.drop_table("city_sources")
