"""The Procrastinate app: the job queue, in Postgres (spec: "Job pipeline and API").

The API defers jobs through this app by task name and never imports the tasks themselves, which
would pull the harness and the solvers into its process (import-linter contracts). The worker loads
the tasks from `import_paths`:

    procrastinate --app=backend.jobs.app.app worker --queues=trips
"""

from typing import Any

import psycopg_pool
from procrastinate import App, PsycopgConnector

from backend.db.session import sync_database_url

PLAN_TRIP = "plan_trip"
TRIPS_QUEUE = "trips"


def _pool(**kwargs: Any) -> psycopg_pool.AsyncConnectionPool:
    # The database URL is read when the app opens, not at import: importing has no side effects.
    return psycopg_pool.AsyncConnectionPool(sync_database_url(), **kwargs)


app = App(connector=PsycopgConnector(pool_factory=_pool), import_paths=["backend.jobs.tasks"])
