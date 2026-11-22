# Waypoint

An agentic travel planner. Describe a trip in plain words ("three days in Lisbon for two, under
€900, fado and seafood") and Waypoint plans it day by day: every stop open when you arrive, walks
timed, the total under your budget, and an honest label on anything it couldn't check.

A language model understands the request, searches for places with tools and explains the plan;
constraint solvers do the scheduling. Neither does the other's job. Any city works: one Waypoint
hasn't mapped yet is built from OpenStreetMap during the request.

- Design: `Waypoint — technical specification and build plan.md`
- Decisions: `DECISIONS.md` (locked choices and their reasons)
- State of the build, and how to pick it up: `HANDOFF.md`
- Data sources and licences: `CREDITS.md`
- Demo walkthrough: `docs/demo-script.md`

## How a plan gets made

```
request ─► parse (model) ─► find the city (built on demand if new)
        ─► agent loop: search places by meaning + location (pgvector, PostGIS)
        ─► live checks: hours and closures on the web, corroborated before they change anything
        ─► solve: stay area, daily routes, opening hours, budget (OR-Tools)
        ─► explain (model) ─► itinerary, streamed to the browser stage by stage
```

When something fails, the plan degrades instead of failing, and says so: walking times estimated
from distance if routing is down, stops flagged when they couldn't be checked, a basic itinerary
with an apology if the full pipeline can't finish.

## Quickstart

Needs Docker Desktop, Node 20+ with pnpm (for the frontend), and an OpenRouter API key.

```bash
cp .env.example .env              # fill in OPENROUTER_API_KEY; TAVILY_API_KEY for live checks
docker compose up -d --build      # db, migrations, API on localhost:8000
curl http://127.0.0.1:8000/health
```

`/health` returns `200 {"status":"ok","database":"ok","schema_revision":"..."}` once the database is
up and migrated, and `503` otherwise.

To plan trips you also need the worker (it runs the planner), and for a curated city its walking
graph (see "Walking times"):

```bash
docker compose --profile routing up -d --build worker osrm
```

Then the frontend:

```bash
pnpm --dir frontend install
pnpm --dir frontend dev           # http://localhost:5173 (it forwards /api to the API)
```

| Service | What it does |
|---|---|
| `db` | Postgres 16 with pgvector and PostGIS. Data lives in the `pgdata` volume (`down -v` wipes it). On the host at **localhost:5433**. |
| `migrate` | Runs `alembic upgrade head` once, then exits. The API waits for it. |
| `api` | FastAPI on **localhost:8000**: `POST /trips`, `GET /trips/{id}`, `GET /trips/{id}/events` (server-sent events), `/map/*`. |
| `worker` | Plans queued trips (Procrastinate jobs). |
| `builder` | Builds cities queued from the dev portal, `BUILD_CONCURRENCY` (4) at once. |
| `router` | Builds a walking graph for each region a curated build needs, and serves them all (on the host at **localhost:5001**, `/graphs` lists them). |
| `osrm` | The original single-region router (`routing` profile); `router` serves its graph too. |

**Costs.** Each trip spends real money on model calls, capped per trip (`LLM_TRIP_BUDGET_USD`): about
$0.10–0.15 for a city already loaded, more with live checks (about $0.30 in testing) or when a new
city is built. Live checks also use Tavily searches.

### Frontend settings

`frontend/.env` (git-ignored; see `frontend/.env.example`):

- `VITE_MAP_STYLE_URL`: a vector map style, e.g. CARTO Voyager with a free key from
  <https://carto.com/basemaps/apikey>. Without it, OpenStreetMap's own tiles are used, which is
  fine for development only.
- The API caps CARTO requests at `MAP_TILE_MONTHLY_LIMIT` (980,000 of the 1M free each month):
  browsers report what they fetch, and maps drop the basemap once the month is used up.

## Cities

**Any city, on demand.** A trip naming a city Waypoint doesn't have builds it during the request:
Nominatim finds it, Overpass returns its places and streets, the curated loader parses opening hours,
Wikivoyage supplies descriptions, and everything is saved so the next trip there is fast. A build
takes a few minutes on public OpenStreetMap servers. Walking times in such a city are straight-line
estimates, labeled as such. To build one ahead of a trip:

```bash
docker compose run --rm worker python -m backend.pipeline.on_demand "Lisbon, Portugal"
```

**Curated cities** go through the full offline pipeline instead (real walking routes, model-written
descriptions). New Orleans is the first. A city's entry (its Geofabrik extract, OSM boundary,
timezone, holidays, Wikivoyage article) lives in the database, written from the world city
catalog, so no code change is needed. Load the catalog once, define the city, then build it from
the repository root of the checkout that holds `data/`:

```bash
docker compose run --rm dev python -m backend.pipeline.city_catalog load          # once
docker compose run --rm dev python -m backend.pipeline.city_sources define Savannah --country US
scripts/add_city.sh savannah-us --dry-run           # see every step first
scripts/add_city.sh savannah-us                     # descriptions as written (free)
scripts/add_city.sh savannah-us --llm-descriptions  # model-rewritten descriptions (~$0.10+)
```

**From the dev portal** instead: in *Build jobs*, pick up to 10 catalog cities, choose curated or
on-demand (with the projected cost, time and disk for each), and queue them. The `builder` service
(`docker compose up -d builder router`) runs the same steps for each city in parallel, saves straight
to the database, and the portal shows every city's stages as they happen. For a region without a
walking graph, the `router` service builds one (once per region, one region at a time; a large
region can take an hour and several GB of memory) and serves it, with no `.env` change or restart.

The script downloads the extract (logged in `data/raw/SNAPSHOT.md`), runs the four steps below, builds the
walking graph and starts a router for its region (registered in `.env`), then prints a summary.
The steps one at a time:

```bash
docker compose run --rm worker python -m backend.pipeline.ingest_osm new-orleans --snapshot-date 2026-10-13
docker compose run --rm worker python -m backend.pipeline.aspects new-orleans
docker compose run --rm worker python -m backend.pipeline.ingest_wikivoyage new-orleans
docker compose run --rm worker python -m backend.pipeline.embed new-orleans
```

Run them in this order; each is safe to re-run. Cities are defined in `backend/pipeline/cities.py`.

| Step | What it does | Time |
|---|---|---|
| `ingest_osm` | Places, opening hours and aspect features inside the city's boundary. | ~90 s |
| `aspects` | Walkability, noise and value scores, in SQL. | seconds |
| `ingest_wikivoyage` | Matches Wikivoyage listings to places and rewrites them with the cheap model (New Orleans cost $0.12). `--dry-run` previews; `--resume-batch <id>` collects an interrupted batch instead of paying again. | ~1 min |
| `embed` | Embeds every place with the local `bge-base` model (downloaded once, ~440 MB). | ~1 min |

### Walking times (OSRM)

Build the walking graph once per extract (a few minutes, ~730 MB in `data/osrm/`), then start it:

```bash
docker compose run --rm osrm-prepare louisiana-latest
docker compose --profile routing up -d osrm
```

Or let the `router` service do both: it serves every finished graph in `data/osrm/`, and builds one
on request (`curl -X POST localhost:5001/graphs/louisiana-latest`, from `data/raw/<name>.osm.pbf`).
The API and worker find its graphs through `ROUTER_SERVICE_URL`; routers in `OSRM_ROUTERS` and
`OSRM_GRAPH` still come first.

## Planning from the command line

```bash
docker compose run --rm dev python -m backend.harness.run "Two nights in New Orleans from Nov 12 for two, live jazz and Creole food, about $900"
```

Prints the plan, each stage, and every model call with its tokens and cost; `--max-cost-usd` ($1 by
default) stops it from spending more. Prompts live in `backend/harness/prompts/`, one versioned file
each.

## Evaluation

`eval/` scores itineraries from any planner against the database, so planners can be compared on
the same requests.

- **Dataset**: one JSON file per request in `eval/dataset/<city>/` (30 for New Orleans): the text a
  person would type, the constraints it implies, a difficulty and a snapshot date.
  `python -m eval.dataset validate` checks every case against the database.
- **Checker** (`eval/checker.py`): flags made-up places, visits while closed, too little time to
  walk between stops, plans over budget, and plans that ignore the request. What the database can't
  settle is listed as unverified, never passed.
- **Arms**:

| Arm | What it is |
|---|---|
| `baseline` | One model call with the request and no tools. |
| `baseline_rag` | Waypoint's retrieval, then one model call with the places and their hours; no solver. |
| `waypoint` | The full pipeline, as the worker runs it. |
| `replay:<dir>` | Plans saved as `<dir>/<case id>.json` from any source. Free. |

Model arms **cost money**. Run under a container name, so a run can really be stopped (stopping the
client alone can leave it running):

```bash
docker compose --profile routing up -d osrm
docker compose run --rm --name waypoint-eval dev python -m eval.run_eval --arms baseline,baseline_rag,waypoint --limit 3 --max-cost-usd 1
docker stop waypoint-eval
```

Each run writes `eval/results/<timestamp>/`: `results.jsonl` (one line per case, written as it
finishes), `summary.json`, `summary.md` and `report.html` (charts). It stops at `--max-cost-usd`
($5) or `--max-minutes` (30); `--case-seconds` (180) is the full pipeline's budget per case.
`python -m eval.report <run dir>` redoes an old run's charts.

**Search quality** is measured separately against hand-labeled answers (`eval/relevance/<city>.json`):

```bash
docker compose run --rm dev python -m eval.retrieval_eval
```

## Checks

Lint, types and tests run in the `dev` container, so they behave the same on every machine (and
because Windows Smart App Control blocks Python's compiled tools on the host):

```bash
docker compose run --rm dev ruff check .
docker compose run --rm dev ruff format --check .
docker compose run --rm dev mypy
docker compose run --rm dev lint-imports
docker compose run --rm dev pytest
pnpm --dir frontend build           # type-checks and builds the frontend
```

CI runs all of them on every pull request. The first four also run as a git pre-commit hook in the
`dev` container; install it once per clone:

```bash
cp .githooks/pre-commit "$(git rev-parse --git-common-dir)/hooks/pre-commit"
```

## Migrations

```bash
docker compose run --rm dev alembic revision --autogenerate -m "describe the change"
docker compose run --rm dev alembic upgrade head
```

Autogenerate compares the database with `backend/db/models.py`. The `migrate` service bakes
`alembic/` into its image, so `docker compose up --build` picks up new revisions.

## Credits

Map data © OpenStreetMap contributors (ODbL). Descriptions from Wikivoyage (CC BY-SA), linked to
their pages. Exchange rates by ExchangeRate-API. Map tiles by CARTO. The full list, with licences
and what each requires, is in `CREDITS.md`.
