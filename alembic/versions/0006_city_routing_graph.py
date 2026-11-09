"""cities.routing_graph: which OSRM walking graph covers each city.

Cities already loaded get theirs from the city registry (backend/pipeline/cities.py), the same value
the next ingest writes; a city not in the registry keeps NULL and plans with estimated times.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from backend.pipeline.cities import CITIES

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cities", sa.Column("routing_graph", sa.Text(), nullable=True))
    update = sa.text("UPDATE cities SET routing_graph = :graph WHERE slug = :slug")
    for city in CITIES.values():
        op.execute(update.bindparams(graph=city.routing_graph, slug=city.slug))


def downgrade() -> None:
    op.drop_column("cities", "routing_graph")
