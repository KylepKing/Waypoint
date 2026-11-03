# Waypoint — session handoff

Written 2026-10-27 at the end of a long build session (Phases 1–6). Read this first in a new
session, then `DECISIONS.md`, then the spec section for the phase you are starting.

---

## 1. Where things stand

**Phases 1–6 are complete and merged to `main`** (PRs #1–#18, all CI-green). Next is **Phase 7 —
Jobs, API, streaming**.

| Phase | What exists | Key paths |
|---|---|---|
| 1 Foundation | Docker Compose, Postgres (pgvector + PostGIS), FastAPI `/health`, config, Alembic, tooling | `docker-compose.yml`, `backend/config.py`, `backend/api/` |
| 2 Data pipeline | Schema, OSM ingest, hours parser, aspects, Wikivoyage descriptions, embeddings, OSRM | `backend/pipeline/`, `alembic/versions/0002_data_model.py` |
| 3 Solvers | Itinerary routing (OR-Tools), greedy fallback, budget knapsack, stay-area, meal slots, chain | `backend/solvers/` |
| 4 Evaluation | Plan checker, 30-case dataset, runner (arms), CI workflow | `eval/`, `.github/workflows/ci.yml` |
| 5 Retrieval | Hybrid search, solver input builder, hand-labeled relevance set + scorer | `backend/retrieval/`, `eval/retrieval_eval.py`, `eval/relevance/` |
| 6 Agent harness | Gateway chat (retries, breaker, caching, per-trip cost cap), request parsing, tools, tool loop, orchestrator, run script | `backend/llm/gateway.py`, `backend/harness/` |

**Spec done-when status:** every phase 1–6 met its done-when. Phase 6's was shown with one real run:
a plain-English request → planned, explained itinerary for $0.12 (6 model calls).

**Tests:** 325 pass (`pytest`), plus ruff, strict mypy, import-linter, `alembic check`. CI runs all of
it on every PR and push to main.

**Spend on the OpenRouter key so far: ~$0.40 of the $25 limit** (Wikivoyage descriptions $0.12,
probes, one Phase 6 run $0.12, one Phase 7b API run $0.11).

---

## 2. Onboarding: how to run everything

### Prerequisites already set up on this machine
- Docker Desktop (WSL2, ~15GB RAM), `uv`, Git, `gh` (logged in as KylepKing with `repo` + `workflow`
  scopes), Node/pnpm (for Phase 9).
- `.env` exists (gitignored) with `OPENROUTER_API_KEY` filled. Template: `.env.example`.
- Raw data in `data/raw/` (gitignored): `louisiana-latest.osm.pbf`, the Wikivoyage dump, and
  `SNAPSHOT.md` (snapshot date **2026-10-13**). OSRM graph built in `data/osrm/`.
- New Orleans is fully loaded in the database (1,241 places, 26.5k walking times cached).

### ⚠️ The one thing to know: run Python tools in the `dev` container, not on Windows
Windows Smart App Control on this machine blocks compiled Python modules (mypy, SQLAlchemy, uv's
`.exe` shims). Everything runs in Docker:

```bash
docker compose up -d --wait db                       # database
docker compose --profile routing up -d --wait osrm   # walking-time router (needed by planning)
docker compose run --rm dev pytest -q                # tests (integration tests need db up)
docker compose run --rm dev ruff check .
docker compose run --rm dev ruff format .
docker compose run --rm dev mypy
docker compose run --rm dev lint-imports
docker compose run --rm dev alembic check
```

After changing `pyproject.toml`/`uv.lock` or adding files the worker image needs:
`docker compose --profile tools build dev worker`.

A pre-commit hook runs ruff, mypy and import-linter in the dev container on every commit.

### Useful commands
```bash
# Plan a trip end to end (costs ~$0.10-0.15; capped at --max-cost-usd, default $1)
docker compose run --rm dev python -m backend.harness.run "Two nights in New Orleans from Nov 12 for two, live jazz, about $900"

# The same through the API and the worker (same cost; capped at LLM_TRIP_BUDGET_USD):
docker compose --profile routing up -d --wait
curl -s -X POST localhost:8000/trips -H "Content-Type: application/json" -d '{"request": "..."}'
curl -sN localhost:8000/trips/<trip_id>/events     # live stages, then `end`
curl -s localhost:8000/trips/<trip_id>             # the saved plan

# Search-quality score against the labeled set (free, local model)
docker compose run --rm dev python -m eval.retrieval_eval

# Evaluation dataset check / plan evaluation (baseline arm COSTS money; replay arm is free)
docker compose run --rm dev python -m eval.dataset validate
docker compose run --rm dev python -m eval.run_eval --arms replay:eval/runs/<dir>
docker compose run --rm dev python -m eval.run_eval --arms baseline --limit 3 --max-cost-usd 1

# Rebuild a city's data (pipeline, in the worker container)
docker compose run --rm worker python -m backend.pipeline.ingest_osm new-orleans --snapshot-date 2026-10-13
docker compose run --rm worker python -m backend.pipeline.aspects new-orleans
docker compose run --rm worker python -m backend.pipeline.ingest_wikivoyage new-orleans   # LLM: ~$0.12
docker compose run --rm worker python -m backend.pipeline.embed new-orleans
docker compose run --rm osrm-prepare louisiana-latest
```

### Containers (docker-compose.yml)
`db` (host port **5433**; a native Windows Postgres holds 5432) · `migrate` (one-shot
`alembic upgrade head`) · `api` (port 8000) · `osrm` (profile `routing`, port 5000, graph from
`OSRM_GRAPH`) · `worker` (the Procrastinate job worker, 2 replicas, started by `up`; the same image
runs the pipeline CLIs via `run`) · `dev` (profile `tools`) · `osrm-prepare` (one-shot).

---

## 3. Architecture map

Request flow (Phase 6, synchronous; Phase 7 makes it a job):

```
plain text ─► harness/constraints.parse_request  (LLM, strict JSON, retry once, else ask a question)
          ─► orchestrator: resolve city (repo.city_slug) + named places (resolve_place: spelling, then meaning)
          ─► harness/loop.run_loop  (LLM + tools: search_places, get_place_details, solve_itinerary)
                 search_places   ─► retrieval/repository.PlaceRepository.search (pgvector+PostGIS+aspects)
                 solve_itinerary ─► retrieval/candidates.build ─► solvers/chain.plan_trip
                                     (budget ─► stay_area ─► itinerary routing, greedy fallback)
          ─► fallback: deterministic retrieval + solve if the loop fails (mode = degraded)
          ─► explain (LLM) ─► TripOutcome (plan, explanation, events, ledger, prompt versions)
```

| Module | Role |
|---|---|
| `backend/config.py` | Every env var, validated at startup. Nothing else reads `os.environ`. |
| `backend/llm/gateway.py` | **Only** module that calls a model. Batch API path (Phase 2) + `Gateway.chat` (Phase 6): retries, circuit breaker, prompt caching, per-trip `Ledger` cap. |
| `backend/harness/` | Constraints parsing, tools, loop, orchestrator, `run.py`, prompts (`prompts/*.md`, versioned). Nothing imports the harness. |
| `backend/retrieval/` | `queries.py` (PlaceQuery, merge, embedder with bge query prefix), `repository.py` (all retrieval SQL), `candidates.py` (solver input). |
| `backend/solvers/` | Pure: no DB/LLM/network (enforced). `models.py` is the contract. |
| `backend/pipeline/` | Offline CLIs: `ingest_osm`, `osm_tags`, `parse_hours`, `aspects`, `wikivoyage`, `ingest_wikivoyage`, `embed`, `matrix`, `cities.py` (city definitions). |
| `backend/names.py` | Name matching for any script (word-agreement rule prevents prefix false matches). |
| `eval/` | `checker.py` (5 violation kinds), `plan.py` (neutral plan format), `reference.py`, `dataset.py` + `dataset/`, `arms.py`, `run_eval.py`, `retrieval_eval.py` + `relevance/`. |

Import-linter contracts (pyproject): solvers are pure; nothing imports the harness (jobs exempt);
the API never imports solvers, even indirectly.

---

## 4. Decisions (full rationale in DECISIONS.md)

1. Demo now, product later. 2. Local embeddings bge-base, 768 dims. 3. City #1 New Orleans.
4. No Yelp; aspects computed in PostGIS. 5. **Models via OpenRouter**: `anthropic/claude-opus-5`
primary, `anthropic/claude-haiku-4.5` cheap (Haiku 4.5 has **no** batch endpoint → direct calls).
6. React frontend at Phase 9. 7. CARTO tiles for dev. **8. Uncovered cities get an on-demand
build** (Phase 8b): OSM via Overpass + Wikivoyage + online hours, **LLM-estimated walking times
labeled as estimates**, Google lookups capped (`ON_DEMAND_MAX_PLACES_LOOKUPS`=30/build,
`PLACES_MONTHLY_BUDGET_USD`). **9. Currency**: prices in the destination's currency plus the user's
home-currency equivalent (home currency from browser locale / IP region, remembered in a cookie);
money becomes minor units + ISO 4217 code. Must land before 8b.

**Settled 2026-10-27:** on-demand cities get opening hours from OSM first, then an LLM web search for
the shortlist only (through the Phase 8 isolated extractor), with Google Places off by default
(decision 8 step 2).

---

## 5. Working with this user (preferences learned)

- **Build for any trip, anywhere.** Never design around New Orleans; it is only the first test city.
  Tests use invented cities ("Testville", "Riverton", "Lakeside"). Keep city specifics in data/config.
- **Break work into parts, one PR each, against `main`.** Don't stack PRs (the user merges as they
  pop up; stacked PRs once merged into side branches instead of main). If a part depends on an
  unmerged PR, say "merge #N first". The user **squash-merges**.
- **Limit LLM spend and report it.** Tests use fakes (`tests/harness/fake_llm.py`, httpx
  MockTransport). Do at most one real end-to-end run per phase, with a cap, and report the exact
  cost (from the ledger and the key's usage: `GET https://openrouter.ai/api/v1/key`). Don't run paid
  evaluations without asking (the user declined a paid baseline run once).
- Wants plain explanations and short status updates; asks for decisions on product questions
  (meal slots, currency, on-demand cities were all user decisions).

---

## 6. Gotchas that cost time this session

- **Shell quoting**: bash heredocs containing apostrophes or nested heredocs repeatedly broke in
  this Git Bash. Write commit messages / PR bodies / scripts to files (scratchpad) with the Write
  tool, then `git commit -F file` / `gh pr create --body-file file`. Never nest heredocs.
- **`\uXXXX` escapes** got mangled by sed/python one-liners; use the Edit tool for such lines.
- **Git Bash path conversion**: `docker compose run ... /scratch/x.py` needs `MSYS_NO_PATHCONV=1`.
- Docker Desktop restarts stop all services; restart `db` (and `osrm`) before integration tests,
  or they silently **skip** (check for "N skipped").
- `pgvector` filtered HNSW search needs `SET LOCAL hnsw.iterative_scan` (done in the repository).
- OR-Tools holds the GIL: threads don't parallelize solves.
- `postgis/postgis:16-*` images are on Debian bullseye (apt repo gone); our DB image is
  `pgvector/pgvector:0.8.7-pg16-bookworm` + PostGIS.
- pytest fixtures shared across test modules go through `tests/integration/conftest.py` (importing
  a fixture into a test module trips ruff F811).

---

## 7. Known issues and follow-ups

| Issue | Where it shows | Notes |
|---|---|---|
| **Opening-hours coverage 31%** | Famous places (City Park, Audubon Park, many jazz clubs) never retrieved: the hours rule excludes places with no OSM hours | Default decision: keep them stored, don't recommend; Phase 8 verification can fill hours. Revisit. |
| **No prices** in OSM | Budget can only constrain the hotel; checker reports costs as unverified | Ties to decision 9 / pricing |
| Weak search for generic text | "cocktail bar" nDCG 0.44, "things for kids" 0.62; "Rawhide" (a leather bar) shows up for jazz | OSM-only descriptions ("X is a bar on Y St") give embeddings little; better descriptions or category hints would help. Measure with `eval.retrieval_eval`. |
| Chain branches crowd results | "beignets and coffee" has 6 repeats in its top 10 | Collapse same-name hits in search |
| Infeasible → "relax lowest-priority constraint" | Not implemented; infeasible plans are returned with `binding_constraint` | Spec degradation ladder, Phase 7 |
| CI doesn't run the eval suite | Needs a loaded city + LLM key in CI | Decide: rebuild city in CI (~15 min) vs self-hosted runner |
| Model choice | Haiku 5.5 is listed at 1/10th of Haiku 4.5's price and supports batch | Changing the cheap model is a decision-5 change; matters for Phase 8 volume |

---

## 8. Next: Phase 7 — Jobs, API, streaming (suggested parts)

Spec: "Procrastinate integration, the endpoints table, progress events over LISTEN/NOTIFY plus SSE
with Last-Event-ID resume, idempotency keys, and the degradation ladder including basic mode."
Done when: `POST /trips` returns in under 200 ms, the event stream shows stages completing, and
killing the verification provider mid-run produces a `degraded` plan rather than an error.

Suggested split (one PR each):
- **7a (done in its PR)** Procrastinate worker + `trips` persistence: run `harness.orchestrator.plan_request` as a
  job (`backend/jobs/tasks.py`), write trips/trip_constraints/trip_days/trip_stops, store the ledger
  (new `llm_calls` table → monthly budget), record prompt versions. The `trip_events` table already
  exists (migration 0002). Worker must keep the solver out of the API's import graph (contract).
- **7b (done in its PR)** API: `POST /trips` (idempotency key), `GET /trips/{id}`, SSE
  `GET /trips/{id}/events` with `Last-Event-ID` replay from `trip_events` then LISTEN/NOTIFY. The
  API defers through `defer_app` (no task imports): Procrastinate imports an app's `import_paths`
  on every `configure_task`, which would load the harness and solvers into the API.
- **7c** Degradation ladder, in parts:
  - **7c-1 (done in its PR)** Basic mode: one cheap-model call from the raw request under the
    spec's notice (`BASIC_NOTICE`, prepended by code), when parse exhausts the gateway's retries or
    the database fails before there is a plan. A solved plan is never swapped for a basic one; a
    spent budget fails the trip. `trips.failure_reason` now also records why a done trip is
    degraded or basic.
  - **7c-2 (done in its PR)** `backend/harness/relax.py`. Infeasible → relax the lowest-priority
    binding constraint, one step per re-solve: an unschedulable must-include becomes optional; a
    budget shortfall first searches hotels without the lodging preferences, then drops paid
    must-includes, priciest first. The budget, dates and day window are never relaxed. Each step
    goes to the explanation (`relaxed_to_fit`, explain@v3); the mode stays full. Too few places
    (fewer than trip days, or no hotel) → one broad search, then degraded (or basic with no hotel
    at all). `search_places` doubles a nearby radius once when it finds too little.
  - **7c-3 (done in its PR)** `backend/breaker.py` is the one circuit breaker, used by the LLM
    gateway and now OSRM (one per worker process). OSRM down or its breaker open → straight-line
    walking estimates held in memory (never stored), trip degraded, explanation says they're
    estimates (explain@v4). Per-stage time budget from the job timeout: the agent loop gets what
    is left after `STAGE_RESERVE_SECONDS` (or is skipped), the explanation call is skipped with
    under one LLM timeout left. Each fallback is saved by stage in `trips.fallbacks` (migration
    0005, also on `GET /trips/{id}`); `python -m eval.fallback_rate` reports the rate by stage.
    Verification gets its breaker when Phase 8 adds the provider.
- **`waypoint` eval arm (done in its PR)** `eval/arms.py` `WaypointArm` runs `plan_request`
  exactly as the worker does (same trip spend cap, time budget, breakers), told only what every
  arm is told. Its plan carries place ids; basic mode scores as no plan; infeasible is a refusal
  with the binding constraint; clarify / unsupported city is a failed run. Fallbacks go into
  results.jsonl and a "Fallbacks by stage" row in summary.md. Paid: run it only when asked, e.g.
  `python -m eval.run_eval --arms waypoint --limit 1 --max-cost-usd 1` (the dev database must
  be migrated to 0005 first).

The spec's Phase 7 text and the endpoints table are in
`Waypoint — technical specification and build plan.md` ("Job pipeline and API", "Degradation and
fallback"). `SETUP-CHECKLIST.md` §4c/§5 have the Procrastinate notes (separate schema; exclude its
tables from autogenerate — already handled in `alembic/env.py`).

---

## 9. Repo hygiene

- Remote branches from merged PRs still exist on GitHub (`phase-3-solvers`, `phase-4a-checker`,
  `phase-4b-dataset-runner`, `phase-5a…`, `phase-5b…`, `phase-6a…`, `phase-6b…`, `ci-workflow`,
  `decision-on-demand-cities`). Safe to delete.
- Local: on `main`, clean, up to date with origin.
- Scratch scripts from this session lived in the session scratchpad and are not in the repo.
