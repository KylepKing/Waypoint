"""cities.kind and cities.osm_ref, for cities built on demand (DECISIONS.md decision 8).

kind: 'curated' (the offline pipeline) or 'on_demand' (built from live OSM during a request).
osm_ref: the OSM object the city is ("relation/5400890"), so a later request for it, in whatever
language or spelling, finds the city it already built.

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-16
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cities", sa.Column("kind", sa.Text(), server_default="curated", nullable=False))
    op.create_check_constraint(op.f("ck_cities_kind"), "cities", "kind IN ('curated', 'on_demand')")
    op.add_column("cities", sa.Column("osm_ref", sa.Text(), nullable=True))
    op.create_unique_constraint(op.f("uq_cities_osm_ref"), "cities", ["osm_ref"])


def downgrade() -> None:
    op.drop_constraint(op.f("uq_cities_osm_ref"), "cities", type_="unique")
    op.drop_column("cities", "osm_ref")
    op.drop_constraint(op.f("ck_cities_kind"), "cities", type_="check")
    op.drop_column("cities", "kind")
