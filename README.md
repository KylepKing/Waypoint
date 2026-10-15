# Waypoint

Agentic travel planner. The full design is in `Waypoint — technical specification and build plan.md`;
locked decisions are in `DECISIONS.md`; setup status is in `SETUP-CHECKLIST.md`.

## Quickstart

Needs Docker Desktop and [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env        # then fill in OPENROUTER_API_KEY
docker compose up -d --build
curl http://localhost:8000/health
```

`/health` returns `200 {"status":"ok","database":"ok","schema_revision":"0001"}` once the database is
up and migrated, and `503` otherwise.

`docker compose up` starts three services:

| Service | What it does |
|---|---|
| `db` | Postgres 16 with pgvector and PostGIS. Data lives in the `pgdata` volume, so `docker compose down` keeps it (`down -v` wipes it). Reachable from the host on **localhost:5433**. |
| `migrate` | Runs `alembic upgrade head` once, then exits. The api waits for it to succeed. |
| `api` | FastAPI on **localhost:8000**. |

## Loading a city

The pipeline runs in the `worker` container, which mounts `data/` read-only. The raw downloads and
their snapshot date are recorded in `data/raw/SNAPSHOT.md`.

```bash
docker compose run --rm worker python -m backend.pipeline.ingest_osm new-orleans --snapshot-date 2026-10-13
docker compose run --rm worker python -m backend.pipeline.aspects new-orleans
```

`ingest_osm` keeps everything inside the city's OSM boundary (Orleans Parish), takes about 90 seconds,
and prints how many places it loaded and how many have usable opening hours. Both commands are safe
to re-run. Cities are defined in `backend/pipeline/cities.py`.

## Checks

Lint, type-check and tests run in a `dev` container with the repo mounted, so they behave the same on
every machine:

```bash
docker compose run --rm dev ruff check .
docker compose run --rm dev ruff format --check .
docker compose run --rm dev mypy
docker compose run --rm dev lint-imports
docker compose run --rm dev pytest
```

The same four checks run as a git pre-commit hook. Install it once with
`uv run python -m pre_commit install`.

Why a container rather than `uv run` on the host: Windows Smart App Control blocks the compiled modules
inside mypy and SQLAlchemy, and the console-script `.exe` shims uv creates in `.venv`. `uv sync` on the
host is still useful for editor autocomplete.

## Migrations

Run Alembic in the `dev` container, which has the repo mounted, so a generated revision file lands in
`alembic/versions/` on your machine:

```bash
docker compose run --rm dev alembic revision --autogenerate -m "describe the change"
docker compose run --rm dev alembic upgrade head
```

Autogenerate compares the database against `backend/db/models.py`. The `migrate` service bakes
`alembic/` into its image, so `docker compose up --build` picks up new revisions.
