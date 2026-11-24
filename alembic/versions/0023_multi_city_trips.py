"""Multi-city trips (decision 13): legs, transfers, suggested cities, the research behind them,
the trip card's fields, and a shared verification evidence cache.

Every existing trip with a city gets one leg (sequence 1) from its city, dates and first day's
hotel, and its days are marked as that leg's, so old trips read the same through the new views.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-23
"""

from collections.abc import Sequence

import pgvector.sqlalchemy
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVENTS = ("parsed", "building", "retrieved", "verified", "solved", "rendered", "failed", "degraded")
NEW_EVENTS = ("suggested", "transfers", "planning")


def upgrade() -> None:
    op.create_table(
        "country_research",
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("geonames_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("wikivoyage_title", sa.Text(), nullable=True),
        sa.Column("listed_as", sa.Text(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("sitelinks", sa.Integer(), nullable=True),
        sa.Column("lead", sa.Text(), nullable=True),
        sa.Column("embedding", pgvector.sqlalchemy.vector.VECTOR(dim=768), nullable=True),
        sa.Column(
            "sources",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("country", "geonames_id", name=op.f("pk_country_research")),
    )
    op.create_table(
        "evidence_cache",
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("place_id", sa.Text(), nullable=False),
        sa.Column("on_date", sa.Date(), nullable=False),
        sa.Column("evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "cached_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("provider", "place_id", "on_date", name=op.f("pk_evidence_cache")),
    )
    op.create_table(
        "transfer_estimates",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("destination", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("distance_km", sa.Float(), nullable=False),
        sa.Column("price_usd", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column(
            "confirmed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transfer_estimates")),
        sa.UniqueConstraint(
            "origin",
            "destination",
            "mode",
            name=op.f("uq_transfer_estimates_origin_destination_mode"),
        ),
    )
    op.create_table(
        "trip_legs",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("city_id", sa.UUID(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("nights", sa.Integer(), nullable=False),
        sa.Column("budget_minor", sa.BigInteger(), nullable=True),
        sa.Column("budget_currency", sa.Text(), nullable=True),
        sa.Column("hotel_place_id", sa.UUID(), nullable=True),
        sa.Column("mode", sa.Text(), server_default="full", nullable=False),
        sa.Column("walking_times", sa.Text(), nullable=True),
        sa.Column(
            "fallbacks",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default="done", nullable=False),
        sa.Column("inputs", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("facts", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("mode IN ('full', 'degraded', 'basic')", name=op.f("ck_trip_legs_mode")),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')", name=op.f("ck_trip_legs_status")
        ),
        sa.ForeignKeyConstraint(
            ["city_id"], ["cities.id"], name=op.f("fk_trip_legs_city_id_cities")
        ),
        sa.ForeignKeyConstraint(
            ["hotel_place_id"], ["places.id"], name=op.f("fk_trip_legs_hotel_place_id_places")
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_trip_legs_trip_id_trips"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_legs")),
        sa.UniqueConstraint("trip_id", "sequence", name=op.f("uq_trip_legs_trip_id_sequence")),
    )
    op.create_table(
        "trip_suggestions",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("round", sa.Integer(), server_default="1", nullable=False),
        sa.Column("geonames_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("score", sa.Float(), nullable=False),
        sa.Column(
            "parts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("reasons", sa.Text(), nullable=True),
        sa.Column("nights", sa.Integer(), nullable=False),
        sa.Column(
            "travel",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("accepted", sa.Boolean(), server_default="false", nullable=False),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["trips.id"],
            name=op.f("fk_trip_suggestions_trip_id_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_suggestions")),
    )
    op.create_table(
        "trip_transfers",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("from_sequence", sa.Integer(), nullable=False),
        sa.Column("to_sequence", sa.Integer(), nullable=False),
        sa.Column("travel_date", sa.Date(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("depart", sa.Time(), nullable=False),
        sa.Column("arrive", sa.Time(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("distance_km", sa.Float(), nullable=False),
        sa.Column("price_minor", sa.BigInteger(), nullable=True),
        sa.Column("price_currency", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("estimated", sa.Boolean(), server_default="true", nullable=False),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["trips.id"],
            name=op.f("fk_trip_transfers_trip_id_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_transfers")),
    )
    op.add_column("trip_days", sa.Column("leg_sequence", sa.Integer(), nullable=True))
    op.add_column(
        "trips", sa.Column("card", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column(
        "trips", sa.Column("open_slots", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column(
        "trips",
        sa.Column(
            "chosen",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )

    op.create_index(op.f("ix_trip_legs_trip_id"), "trip_legs", ["trip_id"])
    op.create_index(op.f("ix_trip_transfers_trip_id"), "trip_transfers", ["trip_id"])
    op.create_index(op.f("ix_trip_suggestions_trip_id"), "trip_suggestions", ["trip_id"])
    op.drop_constraint(op.f("ck_trips_outcome"), "trips", type_="check")
    op.create_check_constraint(
        op.f("ck_trips_outcome"),
        "trips",
        "outcome IN ('planned', 'infeasible', 'clarify', 'suggest', 'unsupported_city')",
    )
    # Multi-city trips report suggestions, transfers and their cities being queued.
    op.drop_constraint(op.f("ck_trip_events_event_type"), "trip_events", type_="check")
    op.create_check_constraint(
        op.f("ck_trip_events_event_type"),
        "trip_events",
        f"event_type IN ({', '.join(repr(k) for k in (*EVENTS, *NEW_EVENTS))})",
    )
    # Every trip with a city becomes a one-leg trip.
    op.execute(
        """
        INSERT INTO trip_legs (trip_id, sequence, name, city_id, start_date, nights,
                               budget_minor, budget_currency, hotel_place_id, mode, walking_times,
                               fallbacks)
        SELECT t.id, 1, c.name, t.city_id, k.start_date, k.nights, k.budget_minor,
               k.budget_currency,
               (SELECT d.hotel_place_id FROM trip_days d WHERE d.trip_id = t.id
                ORDER BY d.day_date LIMIT 1),
               t.mode, t.walking_times, t.fallbacks
        FROM trips t
        JOIN cities c ON c.id = t.city_id
        JOIN trip_constraints k ON k.trip_id = t.id
        """
    )
    op.execute(
        "UPDATE trip_days d SET leg_sequence = 1"
        " WHERE EXISTS (SELECT 1 FROM trip_legs l WHERE l.trip_id = d.trip_id)"
    )


def downgrade() -> None:
    op.execute(
        f"DELETE FROM trip_events WHERE event_type IN ({', '.join(repr(k) for k in NEW_EVENTS)})"
    )
    op.drop_constraint(op.f("ck_trip_events_event_type"), "trip_events", type_="check")
    op.create_check_constraint(
        op.f("ck_trip_events_event_type"),
        "trip_events",
        f"event_type IN ({', '.join(repr(k) for k in EVENTS)})",
    )
    op.execute("UPDATE trips SET outcome = 'clarify' WHERE outcome = 'suggest'")
    op.drop_constraint(op.f("ck_trips_outcome"), "trips", type_="check")
    op.create_check_constraint(
        op.f("ck_trips_outcome"),
        "trips",
        "outcome IN ('planned', 'infeasible', 'clarify', 'unsupported_city')",
    )
    op.drop_column("trips", "chosen")
    op.drop_column("trips", "open_slots")
    op.drop_column("trips", "card")
    op.drop_column("trip_days", "leg_sequence")
    op.drop_table("trip_transfers")
    op.drop_table("trip_suggestions")
    op.drop_table("trip_legs")
    op.drop_table("transfer_estimates")
    op.drop_table("evidence_cache")
    op.drop_table("country_research")
