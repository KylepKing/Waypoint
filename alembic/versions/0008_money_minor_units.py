"""Money as minor units plus an ISO 4217 code (DECISIONS.md decision 9).

- cities.currency: the country's currency, from CLDR (backend/money.py). A place's price is in its
  city's currency, so a trip across countries mixes currencies per city, never per trip.
- places.price_cents -> price_minor.
- trip_constraints.budget_cents -> budget_minor, plus budget_currency (both or neither).
- trips.home_currency: the traveler's own currency, when known (set by the API, decision 9.3).

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-10
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from backend.money import currency_for_country

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("cities", sa.Column("currency", sa.Text(), nullable=True))
    conn = op.get_bind()
    for city_id, country in conn.execute(sa.text("SELECT id, country FROM cities")).all():
        conn.execute(
            sa.text("UPDATE cities SET currency = :currency WHERE id = :id"),
            {"currency": currency_for_country(country), "id": city_id},
        )
    op.alter_column("cities", "currency", nullable=False)

    op.alter_column("places", "price_cents", new_column_name="price_minor")
    op.alter_column("trip_constraints", "budget_cents", new_column_name="budget_minor")
    op.add_column("trip_constraints", sa.Column("budget_currency", sa.Text(), nullable=True))
    # Budgets saved before this were US dollars (the parser asked for budget_usd).
    op.execute("UPDATE trip_constraints SET budget_currency = 'USD' WHERE budget_minor IS NOT NULL")
    op.create_check_constraint(
        op.f("ck_trip_constraints_budget_currency"),
        "trip_constraints",
        "(budget_minor IS NULL) = (budget_currency IS NULL)",
    )
    op.add_column("trips", sa.Column("home_currency", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("trips", "home_currency")
    op.drop_constraint(
        op.f("ck_trip_constraints_budget_currency"), "trip_constraints", type_="check"
    )
    op.drop_column("trip_constraints", "budget_currency")
    op.alter_column("trip_constraints", "budget_minor", new_column_name="budget_cents")
    op.alter_column("places", "price_minor", new_column_name="price_cents")
    op.drop_column("cities", "currency")
