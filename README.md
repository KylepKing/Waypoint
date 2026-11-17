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
docker compose run --rm worker python -m backend.pipeline.ingest_wikivoyage new-orleans
docker compose run --rm worker python -m backend.pipeline.embed new-orleans
```

Run them in this order; each is safe to re-run. Cities are defined in `backend/pipeline/cities.py`.

| Step | What it does | Time |
|---|---|---|
| `ingest_osm` | Places, opening hours and aspect features inside the city's OSM boundary (Orleans Parish). Prints how many places have usable hours. | ~90 s |
| `aspects` | Walkability, noise and value scores, in SQL. | seconds |
| `ingest_wikivoyage` | Matches Wikivoyage listings to places and rewrites them into short descriptions with the cheap model through OpenRouter: the Batch API (half price) when the model has one, direct requests otherwise. Haiku 4.5 has none; New Orleans cost $0.12. Other places get a description built from their OSM tags. `--dry-run` previews matches; places already described aren't re-sent unless `--refresh`. | ~1 min direct; batches take minutes |
| `embed` | Embeds every place with the local `bge-base` model. Downloads the model (~440MB) on first run into the `hf-cache` volume. | ~1 min |

If `ingest_wikivoyage` is interrupted after submitting, rerun it with `--resume-batch <id>` (the id is
logged) to collect the results instead of paying again.

### Walking times (OSRM)

Build the walking graph once per extract (a few minutes, ~730MB in `data/osrm/`), then start the
router. It is behind the `routing` profile so a plain `docker compose up` doesn't need the graph.

```bash
docker compose run --rm osrm-prepare louisiana-latest
docker compose --profile routing up -d osrm
```

`backend/pipeline/matrix.py` fills `travel_times` for a set of places and skips sets already stored.
Later phases call it per request; to try it by hand:

```bash
docker compose run --rm worker python -m backend.pipeline.matrix new-orleans --category attraction --limit 40
```

## Planning a trip

`backend/harness/` turns a plain-English request into an itinerary: the model parses it into
structured constraints, an agent searches for places with tools, the solver plans the days, and the
model writes a short explanation. Needs the database, a loaded city and OSRM running.

```bash
docker compose --profile routing up -d osrm
docker compose run --rm dev python -m backend.harness.run "Two nights in New Orleans from Nov 12 for two, live jazz and Creole food, about $900"
```

It prints the plan, each stage, and every model call with its tokens and cost. A trip stops spending
at `--max-cost-usd` ($1 by default); a typical two-night trip is about six calls and $0.10-0.15.
Prompts live in `backend/harness/prompts/`, one versioned file each.

## Evaluation

`eval/` scores itineraries from any planner against the database, so different planners can be
compared on the same trip requests (spec: Evaluation harness).

- **Dataset**: one JSON file per request in `eval/dataset/<city>/`, each with the text a person would
  type, the structured constraints it implies, a difficulty (easy, medium, hard) and the data
  snapshot it was written against. Any city works; `python -m eval.dataset validate` checks every case
  against the database.
- **Checker** (`eval/checker.py`): flags made-up places, visits outside opening hours, gaps shorter
  than the real travel time, plans over budget, and plans that ignore the request (wrong dates,
  outside the requested hours, a must-include missing). What the database can't settle is listed as
  unverified, not passed.
- **Runner** (`eval/run_eval.py`): runs arms over the dataset and writes
  `eval/results/<timestamp>/` with per-case results and a summary table.

```bash
docker compose --profile routing up -d osrm   # the checker fetches walking times it hasn't cached
docker compose run --rm dev python -m eval.run_eval --arms baseline --limit 3
docker compose run --rm dev python -m eval.run_eval --arms replay:eval/runs/mine
```

| Arm | What it is |
|---|---|
| `baseline` | One LLM call with the request and no tools. **Costs money** (the primary model); `--max-cost-usd` caps a run, $5 by default. |
| `baseline_rag` | LLM with retrieval, no solver. Arrives with Phase 5. |
| `waypoint` | The full pipeline. Arrives with Phases 5-7. |
| `replay:<dir>` | Plans saved as `<dir>/<case id>.json` (a plan, or `{"infeasible": "why"}`), from any source. Free. |

**Search quality** is measured separately, against hand-labeled answers per city in
`eval/relevance/<city>.json` (each query graded: 2 = clearly right, 1 = reasonable). It reports
precision@5, nDCG@10, recall@15 and how often one name (a chain's branches) repeats in the top 10:

```bash
docker compose run --rm dev python -m eval.retrieval_eval
```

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

The same four checks run as a git pre-commit hook (`.githooks/pre-commit`), in the `dev` container,
so it needs Docker running but no Python on the host. Install it once per clone (every worktree
shares it):

```bash
cp .githooks/pre-commit "$(git rev-parse --git-common-dir)/hooks/pre-commit"
```

It only checks, never edits: if ruff or ruff format fails, fix with `docker compose run --rm dev
ruff check --fix <files>` or `ruff format <files>`, stage and commit again.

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
