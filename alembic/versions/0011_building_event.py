"""trip_events.event_type gains 'building': a city built on demand during the trip (decision 8).

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-17
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("parsed", "retrieved", "verified", "solved", "rendered", "failed", "degraded")
AFTER = ("parsed", "building", "retrieved", "verified", "solved", "rendered", "failed", "degraded")


def _check(kinds: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_trip_events_event_type"), "trip_events", type_="check")
    listed = ", ".join(f"'{k}'" for k in kinds)
    op.create_check_constraint(
        op.f("ck_trip_events_event_type"), "trip_events", f"event_type IN ({listed})"
    )


def upgrade() -> None:
    _check(AFTER)


def downgrade() -> None:
    op.execute("DELETE FROM trip_events WHERE event_type = 'building'")
    _check(BEFORE)
