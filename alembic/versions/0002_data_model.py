"""All tables from the spec's data model, with the DECISIONS.md deltas.

Departures from the spec's DDL are commented in backend/db/models.py. Generated with
`alembic revision --autogenerate`; `alembic check` confirms models and schema agree.

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from geoalchemy2 import Geography
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "cities",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("country", sa.Text(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column(
            "bbox",
            Geography(
                geometry_type="POLYGON",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
            ),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cities")),
        sa.UniqueConstraint("slug", name=op.f("uq_cities_slug")),
    )
    op.create_table(
        "osm_features",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("city_id", sa.UUID(), nullable=False),
        sa.Column("osm_id", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column(
            "geom",
            Geography(
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["city_id"],
            ["cities.id"],
            name=op.f("fk_osm_features_city_id_cities"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_osm_features")),
        sa.UniqueConstraint(
            "city_id", "osm_id", "kind", name=op.f("uq_osm_features_city_id_osm_id_kind")
        ),
    )
    op.create_index(
        "ix_osm_features_city_id_kind", "osm_features", ["city_id", "kind"], unique=False
    )
    op.create_index(
        "ix_osm_features_geom", "osm_features", ["geom"], unique=False, postgresql_using="gist"
    )
    op.create_table(
        "places",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("city_id", sa.UUID(), nullable=False),
        sa.Column("osm_id", sa.Text(), nullable=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column(
            "location",
            Geography(
                geometry_type="POINT",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("description_source", sa.Text(), nullable=True),
        sa.Column("description_source_url", sa.Text(), nullable=True),
        sa.Column("visit_min_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("visit_max_minutes", sa.Integer(), server_default="90", nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=True),
        sa.Column("opening_hours_raw", sa.Text(), nullable=True),
        sa.Column(
            "osm_tags",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("embedding", Vector(dim=768), nullable=True),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        sa.Column("embedded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "category IN ('hotel', 'attraction', 'restaurant', 'venue')",
            name=op.f("ck_places_category"),
        ),
        sa.CheckConstraint(
            "description_source IS NULL OR description_source IN ('wikivoyage', 'osm')",
            name=op.f("ck_places_description_source"),
        ),
        sa.CheckConstraint(
            "visit_min_minutes <= visit_max_minutes", name=op.f("ck_places_visit_range")
        ),
        sa.ForeignKeyConstraint(["city_id"], ["cities.id"], name=op.f("fk_places_city_id_cities")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_places")),
        sa.UniqueConstraint("city_id", "osm_id", name=op.f("uq_places_city_id_osm_id")),
    )
    op.create_index("ix_places_city_id_category", "places", ["city_id", "category"], unique=False)
    op.create_index(
        "ix_places_embedding",
        "places",
        ["embedding"],
        unique=False,
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.create_index(
        "ix_places_location", "places", ["location"], unique=False, postgresql_using="gist"
    )
    op.create_table(
        "trips",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("city_id", sa.UUID(), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("raw_request", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="queued", nullable=False),
        sa.Column("mode", sa.Text(), server_default="full", nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("mode IN ('full', 'degraded', 'basic')", name=op.f("ck_trips_mode")),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'done', 'failed')", name=op.f("ck_trips_status")
        ),
        sa.ForeignKeyConstraint(["city_id"], ["cities.id"], name=op.f("fk_trips_city_id_cities")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trips")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_trips_idempotency_key")),
    )
    op.create_table(
        "opening_hours",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("place_id", sa.UUID(), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),
        sa.Column("opens", sa.Time(), nullable=False),
        sa.Column("closes", sa.Time(), nullable=False),
        sa.Column("crosses_midnight", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to",
            name=op.f("ck_opening_hours_valid_range"),
        ),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name=op.f("ck_opening_hours_weekday")),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["places.id"],
            name=op.f("fk_opening_hours_place_id_places"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_opening_hours")),
    )
    op.create_index(
        "ix_opening_hours_place_id_weekday", "opening_hours", ["place_id", "weekday"], unique=False
    )
    op.create_table(
        "place_aspects",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("place_id", sa.UUID(), nullable=False),
        sa.Column("aspect", sa.Text(), nullable=False),
        sa.Column("score", sa.REAL(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("sample_size", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "aspect IN ('noise', 'walkability', 'value')", name=op.f("ck_place_aspects_aspect")
        ),
        sa.CheckConstraint("source IN ('computed', 'prose')", name=op.f("ck_place_aspects_source")),
        sa.CheckConstraint("score BETWEEN -1.0 AND 1.0", name=op.f("ck_place_aspects_score")),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["places.id"],
            name=op.f("fk_place_aspects_place_id_places"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_place_aspects")),
        sa.UniqueConstraint("place_id", "aspect", name=op.f("uq_place_aspects_place_id_aspect")),
    )
    op.create_table(
        "travel_times",
        sa.Column("origin_id", sa.UUID(), nullable=False),
        sa.Column("dest_id", sa.UUID(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("seconds", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "mode IN ('walk', 'transit', 'drive')", name=op.f("ck_travel_times_mode")
        ),
        sa.ForeignKeyConstraint(
            ["dest_id"],
            ["places.id"],
            name=op.f("fk_travel_times_dest_id_places"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["origin_id"],
            ["places.id"],
            name=op.f("fk_travel_times_origin_id_places"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("origin_id", "dest_id", "mode", name=op.f("pk_travel_times")),
    )
    op.create_table(
        "trip_constraints",
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("nights", sa.Integer(), nullable=False),
        sa.Column("travelers", sa.Integer(), server_default="1", nullable=False),
        sa.Column("budget_cents", sa.Integer(), nullable=True),
        sa.Column("day_start", sa.Time(), server_default="09:00", nullable=False),
        sa.Column("day_end", sa.Time(), server_default="22:00", nullable=False),
        sa.Column(
            "interests",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "lodging_prefs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["trips.id"],
            name=op.f("fk_trip_constraints_trip_id_trips"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("trip_id", name=op.f("pk_trip_constraints")),
    )
    op.create_table(
        "trip_days",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("day_date", sa.Date(), nullable=False),
        sa.Column("hotel_place_id", sa.UUID(), nullable=True),
        sa.ForeignKeyConstraint(
            ["hotel_place_id"], ["places.id"], name=op.f("fk_trip_days_hotel_place_id_places")
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_trip_days_trip_id_trips"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_days")),
        sa.UniqueConstraint("trip_id", "day_date", name=op.f("uq_trip_days_trip_id_day_date")),
    )
    op.create_table(
        "trip_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "event_type IN ('parsed', 'retrieved', 'verified', 'solved', 'rendered', 'failed', 'degraded')",
            name=op.f("ck_trip_events_event_type"),
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"], ["trips.id"], name=op.f("fk_trip_events_trip_id_trips"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_events")),
        sa.UniqueConstraint("trip_id", "seq", name=op.f("uq_trip_events_trip_id_seq")),
    )
    op.create_table(
        "verifications",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("place_id", sa.UUID(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("source_domain", sa.Text(), nullable=False),
        sa.Column("finding", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Text(), nullable=False),
        sa.Column("evidence_quote", sa.Text(), nullable=True),
        sa.Column("applied", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "confidence IN ('high', 'medium', 'low')", name=op.f("ck_verifications_confidence")
        ),
        sa.CheckConstraint(
            "finding IN ('open', 'permanently_closed', 'temporarily_closed', 'hours_changed', 'unknown')",
            name=op.f("ck_verifications_finding"),
        ),
        sa.ForeignKeyConstraint(
            ["place_id"], ["places.id"], name=op.f("fk_verifications_place_id_places")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_verifications")),
    )
    op.create_index(
        "ix_verifications_place_id_checked_at",
        "verifications",
        ["place_id", sa.literal_column("checked_at DESC")],
        unique=False,
    )
    op.create_table(
        "opening_hours_exceptions",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("place_id", sa.UUID(), nullable=False),
        sa.Column("exception_date", sa.Date(), nullable=False),
        sa.Column("is_closed", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("opens", sa.Time(), nullable=True),
        sa.Column("closes", sa.Time(), nullable=True),
        sa.Column("crosses_midnight", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("verification_id", sa.UUID(), nullable=True),
        sa.CheckConstraint(
            "source IN ('osm', 'verification', 'manual')",
            name=op.f("ck_opening_hours_exceptions_source"),
        ),
        sa.CheckConstraint(
            "(is_closed AND opens IS NULL AND closes IS NULL) OR (NOT is_closed AND opens IS NOT NULL AND closes IS NOT NULL)",
            name=op.f("ck_opening_hours_exceptions_closed_or_hours"),
        ),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["places.id"],
            name=op.f("fk_opening_hours_exceptions_place_id_places"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["verification_id"],
            ["verifications.id"],
            name=op.f("fk_opening_hours_exceptions_verification_id_verifications"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_opening_hours_exceptions")),
        sa.UniqueConstraint(
            "place_id",
            "exception_date",
            "source",
            "opens",
            name=op.f("uq_opening_hours_exceptions_place_id_exception_date_source_opens"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_table(
        "trip_stops",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("day_id", sa.UUID(), nullable=False),
        sa.Column("place_id", sa.UUID(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("arrival", sa.Time(), nullable=False),
        sa.Column("departure", sa.Time(), nullable=False),
        sa.Column("travel_minutes_from_previous", sa.Integer(), nullable=True),
        sa.Column("verified", sa.Boolean(), server_default="false", nullable=False),
        sa.ForeignKeyConstraint(
            ["day_id"],
            ["trip_days.id"],
            name=op.f("fk_trip_stops_day_id_trip_days"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["place_id"], ["places.id"], name=op.f("fk_trip_stops_place_id_places")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trip_stops")),
        sa.UniqueConstraint("day_id", "sequence", name=op.f("uq_trip_stops_day_id_sequence")),
    )


def downgrade() -> None:
    op.drop_table("trip_stops")
    op.drop_table("opening_hours_exceptions")
    op.drop_index("ix_verifications_place_id_checked_at", table_name="verifications")
    op.drop_table("verifications")
    op.drop_table("trip_events")
    op.drop_table("trip_days")
    op.drop_table("trip_constraints")
    op.drop_table("travel_times")
    op.drop_table("place_aspects")
    op.drop_index("ix_opening_hours_place_id_weekday", table_name="opening_hours")
    op.drop_table("opening_hours")
    op.drop_table("trips")
    op.drop_index("ix_places_location", table_name="places", postgresql_using="gist")
    op.drop_index(
        "ix_places_embedding",
        table_name="places",
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
    )
    op.drop_index("ix_places_city_id_category", table_name="places")
    op.drop_table("places")
    op.drop_index("ix_osm_features_geom", table_name="osm_features", postgresql_using="gist")
    op.drop_index("ix_osm_features_city_id_kind", table_name="osm_features")
    op.drop_table("osm_features")
    op.drop_table("cities")
