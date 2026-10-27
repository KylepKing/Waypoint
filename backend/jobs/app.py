"""The Procrastinate apps: the job queue, in Postgres (spec: "Job pipeline and API").

Two apps on the same queue, because Procrastinate imports an app's `import_paths` whenever a job
is deferred through it (`configure_task`), not only in the worker:

- `app`, the worker's, loads the tasks (backend.jobs.tasks, and with them the harness and solvers):

      procrastinate --app=backend.jobs.app.app worker --queues=trips

- `defer_app`, the API's, has no tasks and defers by name, so the API process never imports the
  harness or the solvers (import-linter checks the code; tests/test_imports.py checks the runtime).
"""

from typing import Any

import psycopg_pool
from procrastinate import App, PsycopgConnector

from backend.db.session import sync_database_url

PLAN_TRIP = "plan_trip"
TRIPS_QUEUE = "trips"
# LISTEN/NOTIFY channel for trip progress (spec: "Progress events"). The payload is the trip id; a
# listener reads that trip's events past the last sequence number it saw, then its status.
EVENTS_CHANNEL = "trip_events"


def _pool(**kwargs: Any) -> psycopg_pool.AsyncConnectionPool:
    # The database URL is read when the app opens, not at import: importing has no side effects.
    return psycopg_pool.AsyncConnectionPool(sync_database_url(), **kwargs)


app = App(connector=PsycopgConnector(pool_factory=_pool), import_paths=["backend.jobs.tasks"])
defer_app = App(connector=PsycopgConnector(pool_factory=_pool))
