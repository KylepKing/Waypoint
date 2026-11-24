"""The Procrastinate apps: the job queue, in Postgres (spec: "Job pipeline and API").

Two apps on the same queue, because Procrastinate imports an app's `import_paths` whenever a job
is deferred through it (`configure_task`), not only in the worker:

- `app`, the worker's, loads the tasks (backend.jobs.tasks, and with them the harness and solvers):

      procrastinate --app=backend.jobs.app.app worker --queues=trips
      procrastinate --app=backend.jobs.app.app worker --queues=builds --concurrency=4

- `defer_app`, the API's, has no tasks and defers by name, so the API process never imports the
  harness or the solvers (import-linter checks the code; tests/test_imports.py checks the runtime).
"""

from typing import Any

import psycopg_pool
from procrastinate import App, PsycopgConnector

from backend.db.session import sync_database_url

PLAN_TRIP = "plan_trip"
# A multi-city trip (decision 13): each city planned by its own job, then joined by one more.
PLAN_LEG = "plan_leg"
FINISH_TRIP = "finish_trip"
TRIPS_QUEUE = "trips"
# City builds from the dev portal (decision 12, part 5): one job per city, run by the builder.
BUILD_CITY = "build_city"
BUILDS_QUEUE = "builds"
# LISTEN/NOTIFY channel for trip progress (spec: "Progress events"). The payload is the trip id; a
# listener reads that trip's events past the last sequence number it saw, then its status.
EVENTS_CHANNEL = "trip_events"


def _pool(**kwargs: Any) -> psycopg_pool.AsyncConnectionPool:
    # The database URL is read when the app opens, not at import: importing has no side effects.
    return psycopg_pool.AsyncConnectionPool(sync_database_url(), **kwargs)


app = App(
    connector=PsycopgConnector(pool_factory=_pool),
    import_paths=["backend.jobs.tasks", "backend.jobs.builds"],
)
defer_app = App(connector=PsycopgConnector(pool_factory=_pool))
