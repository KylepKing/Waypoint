"""Procrastinate's job-queue schema (Phase 7), applied as one opaque step.

The SQL is Procrastinate's own `schema.sql`, vendored at the pinned version in alembic/sql/ so a fresh
database gets exactly the schema an upgraded one has. We never hand-write or autogenerate these
objects; env.py keeps autogenerate from proposing to drop the procrastinate_* tables.

Upgrading Procrastinate: add a revision that runs the new files from the package's
`sql/migrations/` directory, in order, and bump the pin in pyproject.toml.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-27
"""

import re
from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = Path(__file__).resolve().parent.parent / "sql" / "procrastinate-3.10.0.sql"


def upgrade() -> None:
    # On the raw psycopg cursor with no parameters at all: the file holds several statements and
    # literal `%` signs, which SQLAlchemy's execute paths would hand to psycopg as placeholders.
    dbapi = op.get_bind().connection.dbapi_connection
    assert dbapi is not None
    cur = dbapi.cursor()
    try:
        cur.execute(SCHEMA.read_text(encoding="utf-8"))
    finally:
        cur.close()


def downgrade() -> None:
    sql = SCHEMA.read_text(encoding="utf-8")
    # Tables first (their triggers go with them), then the functions and types they used.
    for kind in ("TABLE", "FUNCTION", "TYPE"):
        for name in reversed(re.findall(rf"^CREATE {kind} (procrastinate_\w+)", sql, re.M)):
            op.execute(f"DROP {kind} IF EXISTS {name} CASCADE")
