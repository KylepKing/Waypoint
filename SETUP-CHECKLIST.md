# Waypoint — pre-build setup checklist

Everything to decide, install, sign up for, download, and configure before/while building.
Companion to `Waypoint — technical specification and build plan.md`. Items are tagged with the
build phase they block, so you only have to do what the next phase needs.

Legend: **[P1]**–**[P10]** = blocks that build phase · **[LEAD]** = external approval, start early ·
**[VERIFY]** = confirm current pricing/terms yourself

---

## 0. Decisions — all settled

Locked on 2026-09-29. Full rationale and the resulting schema deltas are in **[DECISIONS.md](DECISIONS.md)**.

| # | Decision | Choice |
|---|---|---|
| 1 | Positioning | Demo now, product later — architecture kept swappable |
| 2 | Embeddings | Local `sentence-transformers` / `BAAI/bge-base-en-v1.5`, **768 dims** |
| 3 | City #1 | New Orleans (Louisiana extract, `America/Chicago`) |
| 4 | Aspect data | Wikivoyage prose + OSM tags only — **no Yelp**; aspects computed in PostGIS |
| 5 | Models | `anthropic/claude-opus-5` primary, `anthropic/claude-haiku-4.5` for extraction — **via OpenRouter** |
| 6 | Frontend | Port `index.html` to React + Vite + Tailwind + TanStack Query at Phase 9 |
| 7 | Map tiles | CARTO for dev, behind `VITE_MAP_TILE_URL`; provider chosen at launch |
| 8 | Uncovered cities | Built on demand at request time (new Phase 8b); walking times are LLM estimates, labeled; paid lookups capped |
| 9 | Currency | Destination's currency plus the user's home-currency equivalent; home currency detected from their region |

**Nine deltas to the spec follow from these** — see the end of `DECISIONS.md`. The load-bearing ones:
`vector(768)` not `vector(1536)`; a new `osm_features` table; `aspects.py` becomes SQL rather than an LLM
job; `place_aspects` loses `review_count` and the `cleanliness` aspect; no Yelp anywhere.

**Only one open licensing item remains** — the CARTO tiles, which is an env swap. The data layer (OSM +
Wikivoyage) is already commercially clean, which it would not have been with Yelp in the stack.

---

## 1. Local machine prerequisites — ✅ complete (2026-09-29)

Verified on this machine. Versions are what's actually installed, not minimums.

- [x] **[P1] Python 3.12** — `3.12.14`, installed and managed by **uv**, pinned via `.python-version`.
      System Python 3.14 was left untouched. See the note below on why 3.12 rather than 3.14.
- [x] **[P1] `uv`** — `0.12.20`, installed via `winget install astral-sh.uv`. Note that winget put the shim in
      its *package* directory rather than the usual `WinGet\Links`, and added that to the user PATH — so `uv`
      resolves in any new shell but not in one opened before the install.
- [x] **[P1] Docker Desktop for Windows, WSL2 backend** — Docker `29.1.5`, Compose `v5.0.1`, daemon
      `OSType=linux` with the `docker-desktop` WSL2 distro running. Already correct; nothing changed.
- [x] **[P2] Docker memory ≥8GB** — already **15.4GB** available to the daemon. No `.wslconfig` needed
      (WSL defaults to 50% of host RAM, which is comfortably over the bar here).
- [x] **[P2] Free disk** — **246.7GB** free on C:, far over the ~15GB needed.
- [x] **[P9] Node + package manager** — Node `v24.14.1`, pnpm `12.8.1`. Installed pnpm via `npm install -g pnpm`
      because `corepack enable pnpm` needs admin to write into `C:\Program Files\nodejs`.
- [x] **[P1] Git** — `2.52.0`, configured as `KylepKing`.
- [x] **[P1] `.env` / `.env.example` pair with `.env` gitignored** — both created. Verified with
      `git check-ignore`: `.env` is ignored, `.env.example` is tracked via a `!` negation.

### Why Python 3.12 and not the 3.14 already installed

The checklist originally said "3.12, not 3.13 — check OR-Tools wheel availability". That caution was
**unfounded**: `ortools 9.15`, `torch 2.14`, `numpy`, `scikit-learn`, and `pydantic-core` all ship `cp314`
win_amd64 wheels, so the stack would in fact run on 3.14.

3.12 is still the right pin, for a different reason: **the Docker container is what actually runs this code.**
Pinning local and container to the same `python:3.12-slim` eliminates version-skew bugs between your shell and
the worker, and 3.12 is the better-trodden base image. `uv` makes this free — it downloaded its own 3.12 in
4 seconds and never touched the system interpreter.

### Files created by this segment

| File | Tracked? | Purpose |
|---|---|---|
| `.python-version` | yes | Pins `3.12`; `uv` reads it automatically |
| `.gitignore` | yes | Secrets, `data/`, caches, build output, eval artifacts |
| `.env.example` | yes | The template, reflecting `DECISIONS.md` |
| `.env` | **no** | Your local copy; keys go here and nowhere else |

### One environment wrinkle to know about

`uv python list` warns about three MSYS2 interpreters at `C:\msys64\ucrt64\bin\python*.exe` ("Unknown
operating system: mingw_x86_64_ucrt_gnu"). Harmless — uv just can't introspect them and skips them. There's
also a miniconda 3.13 at `~\miniconda3`. Neither interferes, because `.python-version` + uv's managed
interpreter make the project's Python explicit rather than PATH-dependent. Worth knowing so the warnings
don't read as a problem later.

---

## 2. Accounts, API keys, and affiliate programs

Start the **[LEAD]** rows in week one — affiliate approvals take days to weeks, and Phase 9/10 stalls without them.

| # | Service | Needed for | Phase | Notes |
|---|---|---|---|---|
| 1 | **OpenRouter** | All LLM calls via `llm/gateway.py` | P6 | Create an API key **dedicated to Waypoint** with a **credit limit** on the key, so eval runs are attributable and capped. Prepaid: load credits before the first call. `OPENROUTER_API_KEY`. No Anthropic Console account needed. |
| 2 | **Google Cloud project** | Places API (New) — authoritative hours + business status | P8 | Enable *Places API (New)* only. Create a credential **restricted by API**, not an unrestricted key. Billing card required. **[VERIFY]** per-SKU pricing and the current free monthly call allowance in the console — Google restructured this in 2025, so older "$200 credit" guidance is stale. Set a **budget alert**. |
| 3 | **Brave Search API** | General web verification (closures, renovations, events) | P8 | Free tier is small (~2k queries/month, 1 q/s) and needs a card on file. **[VERIFY]**. Alternatives behind the same `VerificationProvider` interface: **Tavily** (generous free tier, good fit here) or **Exa**. Start with Tavily if Brave's rate limit bites. |
| 4 | **Stay22** (Allez) | Hotel affiliate deep links | P9 **[LEAD]** | Partner signup gives you an **AID**. Allez links are built from a URL so there's no API key, but you can't build links without the AID. Apply now. |
| 5 | **Viator affiliate** | Activity booking links | P9 **[LEAD]** | Approval can take 1–2 weeks and may require a live site. Apply now. |
| 6 | **GetYourGuide partner** | Activity booking links (alt/backup to Viator) | P9 **[LEAD]** | Apply to both, use whichever approves. |
| 7 | ~~Yelp Open Dataset~~ | — | — | **Not needed.** Decision 4 dropped it. No form, no licence, no 5GB download, no entity matching. |
| 8 | **Langfuse** (optional) | LLM tracing, latency, token cost | P6 | Cloud free tier is plenty, or self-host as a 4th compose service. Worth having before Phase 10 — it's where your cost-per-plan metric comes from. |
| 9 | **Map tile provider** | Production basemap | Launch | Deferred by decision 7. CARTO needs no account for dev. |
| 10 | ~~Embedding provider~~ | — | — | **Not needed.** Decision 2 is local, so no key and no vendor. |
| 11 | **GitHub repo + Actions** | CI running the eval suite | P4 | Push this repo to GitHub. Actions free tier covers it. Keys as repo secrets, and give CI a **separate, credit-limited** OpenRouter key. |

Net: **one key required to start** (OpenRouter), two more before Phase 8 (Google Places, Tavily-or-Brave),
and three affiliate applications whose only cost is lead time.

**Key hygiene, do it once:** every key above lives in `.env` only, is read exclusively through
`backend/config.py` (pydantic-settings), and never appears in a prompt template, a log line, or a commit.

---

## 3. Data to download

Two downloads, both free and unauthenticated. No forms, no licence acceptance.

- [x] **[P2] Geofabrik OSM extract** — `north-america/us/louisiana-latest.osm.pbf` (140MB), in `data/raw/`.
      Downloaded **2026-10-13** — this is `cities.snapshot_date`. MD5 checked against Geofabrik's.
- [x] **[P2] Wikivoyage dump** — `enwikivoyage-latest-pages-articles.xml.bz2` from `dumps.wikimedia.org`
      (125MB, dump `20261001`), in `data/raw/`. Downloaded 2026-10-13, MD5 checked. Wikidata is only needed
      if you want coordinates/IDs Wikivoyage lacks; defer it.
- [x] **[P2] Retain two extra OSM layers during ingest** (per decision 4): all POI nodes in the bbox, and
      `highway` geometry for {motorway, trunk, primary, secondary, footway, pedestrian}. These feed the
      computed `walkability` and `noise` aspects. The spec's `ingest_osm.py` throws both away — don't.
      Done: `osm_features` holds POIs, bars, major roads and footways inside the boundary.
- [ ] **[P2] Decide a `data/` layout and gitignore it.** `data/raw/`, `data/processed/`, `data/osrm/`.
      Nothing under `data/` is ever committed.
- [ ] **[P2] Decide where `snapshot_date` comes from** — one date per city per ingest run, stamped on `cities`
      and copied onto every `trips` row. This is what makes the eval reproducible; get it right on day one.

---

## 4. Docker Compose services

Four services: `db`, `api`, `worker`, `osrm`.

### 4a. Postgres — the one real gotcha

- [x] **[P1] You need pgvector AND PostGIS in one image, and no official image ships both.**
      Done in `docker/postgres/Dockerfile`, but **the other way round from the original plan**: it starts
      from `pgvector/pgvector:0.8.7-pg16-bookworm` and installs `postgresql-16-postgis-3`. The planned
      `postgis/postgis:16-3.4` base (and 16-3.5) is frozen on Debian bullseye, which the Postgres apt repo
      has dropped, so `apt-get install postgresql-16-pgvector` 404s on it. Compose uses `build: ./docker/postgres`.
- [x] **[P1] Named volume for pgdata**, so a `compose down` doesn't nuke a 3-hour ingest.
- [x] **[P1] `healthcheck` with `pg_isready`** plus `depends_on: {db: {condition: service_healthy}}` on api and
      worker. Without it, both crash-loop on first boot.
- [ ] **[P2] Bump `maintenance_work_mem`** (≥512MB) before building the HNSW index, or the build crawls:
      `command: postgres -c maintenance_work_mem=512MB -c shared_buffers=1GB`

### 4b. OSRM

- [x] **[P2] Three prep commands, run once per city, then `osrm-routed` serves the result.** Use the
      **foot profile** — the spec's travel mode is walking:
      ```
      osrm-extract   -p /opt/foot.lua  /data/louisiana-latest.osm.pbf
      osrm-partition /data/louisiana-latest.osrm
      osrm-customize /data/louisiana-latest.osrm
      osrm-routed    --algorithm mld  /data/louisiana-latest.osrm
      ```
      The profile must match across all four steps or you get a cryptic mismatch error.
      Done in `docker/osrm/prepare.sh` (osrm-backend v6.0.0, foot profile). Louisiana takes a few
      minutes and produces ~730MB in `data/osrm/`.
- [x] **[P2] Pass `--max-table-size`.** `osrm-routed` caps the `/table` endpoint at **100 coordinates** by
      default and returns a 400 above that. Your candidate sets will exceed it. Use
      `osrm-routed --algorithm mld --max-table-size 1000 /data/....osrm`. Missing this will cost you an afternoon.
      Set to 1000 on the `osrm` service; `matrix.py` also tiles larger sets under the cap.
- [x] **[P2] Script the prep as a one-shot compose profile or Makefile target**, not hand-typed commands —
      you will redo it for city #2.
      `docker compose run --rm osrm-prepare louisiana-latest`.

### 4c. API + worker

- [x] **[P1] Same image, different command.** api → `uvicorn backend.api.main:app`;
      worker → `procrastinate --app=... worker`. Two worker processes is enough per the spec.
      Done for api and the one-shot `migrate` service; the worker joins at Phase 7.
- [ ] **[P1] Worker gets no exposed port**; api exposes 8000.
- [ ] **[P7] The solver must run in the worker only** — OR-Tools blocks the event loop. Make that structurally
      impossible by keeping `solvers/` out of the api's import graph and asserting it in the import-linter contract.

---

## 5. Database setup

- [x] **[P1] Extensions** in the first Alembic migration: `CREATE EXTENSION IF NOT EXISTS vector; postgis; pgcrypto;`
      (`pgcrypto` for `gen_random_uuid()` — cleaner than `uuid-ossp`).
- [x] **[P1] `alembic init`**, point the URL at an env var, and set `compare_type=True` in `env.py` so
      autogenerate notices type changes.
- [ ] **[P1] Procrastinate's schema is separate.** Run `procrastinate schema --apply` (or wrap it in one Alembic
      revision as an opaque step). Do **not** hand-write a jobs table, and do **not** let Alembic autogenerate
      try to drop Procrastinate's tables — exclude them via `include_object` in `env.py`.
- [x] **[P2] All indexes from the spec's DDL**, including the HNSW one. Build HNSW *after* bulk-loading
      embeddings, never before — it's dramatically faster.
      Done in migration `0002`. The HNSW index is created empty there, which is fine at a few thousand
      rows: pgvector inserts into it incrementally. For a bulk reload, drop it and recreate it afterwards.
- [x] **[P7] Add a `trip_events` table — the spec omits it.** The API section requires `Last-Event-ID` resume,
      which needs a monotonic per-trip sequence, but no DDL is given. You need something like:
      ```sql
      CREATE TABLE trip_events (
        id bigserial PRIMARY KEY,
        trip_id uuid NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        seq int NOT NULL,
        event_type text NOT NULL,   -- parsed|retrieved|verified|solved|rendered|failed|degraded
        payload jsonb NOT NULL DEFAULT '{}',
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (trip_id, seq)
      );
      ```
      The SSE endpoint replays `WHERE trip_id = $1 AND seq > $2` on reconnect, then switches to `LISTEN/NOTIFY`.
      Done early, in migration `0002`, with the rest of the data model.
- [ ] **[P8] A retention/purge job for `verifications`.** Google Places terms restrict how long you may cache
      Places content, and `verifications` stores evidence quotes and derived hours from Places responses. Add a
      scheduled delete (e.g. rows older than 30 days) and note the policy in the README. Place IDs are fine to
      keep indefinitely; the content is not. **[VERIFY]** against the current Places ToS.
- [x] **[P2] Set the DB timezone to UTC and keep it there.** All clock times stay local-to-city as `time`
      columns and convert only at the API boundary, per the spec. Mixing the two is the classic bug here.
      Set with `-c timezone=UTC` on the `db` service.

---

## 6. Environment variables

Write this as `.env.example` now, and make `config.py` fail loudly on a missing required var at startup
rather than at first use.

```dotenv
# --- core ---
ENV=local                        # local | ci | prod
LOG_LEVEL=INFO
DATABASE_URL=postgresql+psycopg://waypoint:waypoint@db:5432/waypoint

# --- LLM (Anthropic models, reached through OpenRouter) ---
LLM_PROVIDER=openrouter          # openrouter | anthropic  (interface kept; only openrouter implemented)
OPENROUTER_API_KEY=
LLM_BASE_URL=https://openrouter.ai/api/v1
OPENROUTER_PROVIDER_ONLY=anthropic   # pin the upstream; unset lets OpenRouter route to Bedrock/Vertex too
LLM_MODEL_PRIMARY=anthropic/claude-opus-5
LLM_MODEL_CHEAP=anthropic/claude-haiku-4.5
LLM_MAX_RETRIES=3
LLM_TIMEOUT_SECONDS=60
LLM_MONTHLY_BUDGET_USD=100       # gateway refuses calls past this; cheap insurance

# --- embeddings (decision 2: local, 768 dims) ---
EMBEDDING_PROVIDER=local         # local | voyage | openai  (interface kept; only local implemented)
EMBEDDING_MODEL=BAAI/bge-base-en-v1.5
EMBEDDING_DIM=768
EMBEDDING_QUERY_PREFIX=Represent this sentence for searching relevant passages:
EMBEDDING_CACHE_ENABLED=true

# --- verification ---
VERIFICATION_ENABLED=true
VERIFICATION_PROVIDER=places     # places | web | noop
GOOGLE_PLACES_API_KEY=
WEB_SEARCH_PROVIDER=tavily       # tavily | brave | exa
TAVILY_API_KEY=
BRAVE_API_KEY=
VERIFY_CONCURRENCY=5
VERIFY_TIMEOUT_SECONDS=5
VERIFY_CACHE_TTL_SECONDS=14400
CIRCUIT_BREAKER_THRESHOLD=3
CIRCUIT_BREAKER_RESET_SECONDS=60

# --- OSRM ---
OSRM_URL=http://osrm:5000
OSRM_PROFILE=foot
OSRM_MAX_TABLE_SIZE=1000

# --- solver ---
SOLVER_TIME_LIMIT_SECONDS=10
STAY_AREA_TIER2_ENABLED=true
STAY_AREA_TIER2_BUDGET_SECONDS=30

# --- harness caps (from the spec) ---
AGENT_MAX_ITERATIONS=12
AGENT_WALL_CLOCK_SECONDS=90

# --- affiliates ---
STAY22_AID=
VIATOR_PARTNER_ID=
GETYOURGUIDE_PARTNER_ID=

# --- observability (optional) ---
LANGFUSE_PUBLIC_KEY=
LANGFUSE_SECRET_KEY=
LANGFUSE_HOST=https://cloud.langfuse.com

# --- frontend (Vite; the VITE_ prefix is required to reach the browser) ---
VITE_API_BASE_URL=http://localhost:8000
VITE_MAP_TILE_URL=
VITE_MAP_TILE_ATTRIBUTION=
```

---

## 7. Repo, tooling, and CI

- [x] **[P1] `pyproject.toml`** with `uv` and dependency groups (`dev`, `pipeline`, `eval`), so the api image
      doesn't ship scikit-learn, torch, or the OSM loader. `sentence-transformers` belongs in `pipeline` only.
      Only `dev` exists so far; `pipeline` and `eval` get added with their first dependency.
- [x] **[P1] `ruff`** (lint + format, replaces black/isort) and **`mypy`** (`strict = true` on `solvers/` and
      `harness/` at minimum — those are the modules where a type error is a wrong itinerary).
- [x] **[P1] `pytest`** + `pytest-asyncio` + `pytest-cov`. `testcontainers` or a compose-based test DB for the
      handful of tests that need Postgres.
- [x] **[P1] `import-linter`** with the spec's four module boundaries as contracts. The spec calls this "worth
      enforcing" — it's what lets you hand one phase at a time to an agent without the layers bleeding. Add it in
      Phase 1 while there's nothing to fix.
      Three contracts so far (pure solvers, nothing imports the harness, api never reaches solvers). The
      "only the gateway calls a provider" rule gets its contract in Phase 6, once the `openai` SDK exists.
      `jobs/` is exempt from "nothing imports the harness" — its worker tasks are what run it.
- [x] **[P1] Pre-commit hook** running ruff, mypy, and import-linter. Faster feedback than CI. Now a
      plain shell hook (`.githooks/pre-commit`) that runs them in the `dev` container, since Smart App
      Control blocked the `pre-commit` framework's host-Python launcher.
      The hooks run inside the `dev` container: Windows Smart App Control on this machine blocks the
      compiled modules in mypy and SQLAlchemy on the host, so `uv run mypy` / `pytest` fail outside Docker.
- [ ] **[P4] GitHub Actions**: lint + typecheck + unit tests on every push; the **eval suite on changes to
      `harness/prompts/**` or `solvers/**`**, as the spec requires. Cache `uv` and the OSRM graph.
      Partly done (`.github/workflows/ci.yml`): every PR and push to main runs lint, types, module
      boundaries, migrations, all tests (with Postgres) and a dataset check. Not yet: the eval suite
      itself, which needs a loaded city (OSM ingest + OSRM graph) and an LLM key in CI.
- [x] **[P1] `.gitignore`**: `.env`, `data/`, `__pycache__/`, `.venv/`, `node_modules/`, `dist/`, `*.osrm*`
- [x] **[P1] `README.md`** stub with a real `docker compose up` quickstart. You'll fill it in at Phase 10, but
      the compose invocation should be correct from day one.

---

## 8. Frontend setup

- [ ] **[P9]** `pnpm create vite frontend --template react-ts`
- [ ] **[P9] Tailwind v4** via `@tailwindcss/vite`. The prototype uses the v4 browser build; v4 config is
      CSS-first, not `tailwind.config.js` — don't copy v3 tutorials.
- [ ] **[P9]** `maplibre-gl` (the prototype pins 4.7.1 — keep it) and `@tanstack/react-query`
- [ ] **[P9] Port the design tokens out of `index.html` first.** It already defines the type scale
      (Fraunces / Instrument Sans / JetBrains Mono) and a warm palette. Lift those into Tailwind theme vars
      *before* building components, so the React port doesn't drift visually from the prototype.
- [ ] **[P9] Self-host the three Google fonts** rather than using the CDN link — one less third-party request,
      and it works offline in a demo.
- [ ] **[P9] Vite dev proxy** for `/trips` → `localhost:8000`, so `EventSource` isn't fighting CORS. SSE through
      a misconfigured proxy is a miserable debug; set it up before writing the stream hook.
- [ ] **[P9] CORS on FastAPI** for the dev origin, and confirm your eventual prod proxy doesn't buffer SSE
      (nginx needs `proxy_buffering off`).

---

## 9. Legal and attribution

- [ ] **[P10] OpenStreetMap** — ODbL. "© OpenStreetMap contributors" must be visible on the map (the prototype
      already does this) *and* in the README/about page, since you also use OSM data outside the map.
- [ ] **[P10] Wikivoyage** — CC BY-SA 4.0. Attribution **and** share-alike: if you display derived descriptions,
      credit the source page. Keep the source URL per place at ingest time so you can.
- [ ] **[P8] Google Places** — attribution requirements plus the caching limits in §5.
- [ ] **[P9] Affiliate disclosure** — a visible statement that booking links are affiliate links. Required by the
      FTC in the US and by the affiliate agreements themselves.
- [ ] **[Launch] Tile provider attribution** per whichever provider decision 7 eventually picks. CARTO's own
      attribution string is already in the prototype and stays until then.
- [ ] **[P7] Basic-mode honesty text** shipped verbatim from the spec. Don't soften it.

---

## 10. Rough monthly cost while building

**[VERIFY]** all of these — they're order-of-magnitude, meant to help you set spend limits, not quotes.

| Item | Dev estimate | Notes |
|---|---|---|
| LLM (OpenRouter) | $20–80/mo | Dominated by eval runs (3 arms × ~40 requests). OpenRouter lists Opus 5 at $5/$25 per MTok and Haiku 4.5 at $1/$5 — the same as Anthropic direct — but charges a fee (~5.5%) when you buy credits. Use OpenRouter's **Batch API** (50% off) for the offline Wikivoyage description pass, and **prompt caching** on the agent loop's stable system+tools prefix — a large win here, since the tool schemas never change between requests. |
| Google Places | $0–40/mo | Verification hits it per *candidate*, not per final stop, so it scales with retrieval width. Cache aggressively (the TTL is already in the config). The free monthly allowance may cover dev entirely. |
| Web search | $0 | Tavily/Brave free tiers suffice for dev. |
| Embeddings | $0 local / ~$1 hosted | One-time per city, a few thousand rows. |
| Map tiles | $0 | Free tiers cover dev and a demo. |
| Langfuse | $0 | Free tier. |
| Hosting | $0 | Local Docker until Phase 10. |

Set a credit limit on the OpenRouter key and a budget alert on the GCP project **before** the first eval run.
An eval loop with a bug in it is how people discover overnight bills.

---

## 11. Spec issues worth addressing

Items 1, 2, 3 and 7 are now **resolved** by `DECISIONS.md`. The rest are still open and worth a look when
you reach the relevant phase.

1. ✅ **`vector(1536)` presumed a vendor the stack doesn't otherwise use.** → `vector(768)`, local bge.
2. ✅ **No `trip_events` table**, despite `Last-Event-ID` resume being required. DDL now in §5.
3. ✅ **Yelp's licence didn't match the product framing.** → Yelp dropped; aspects computed from PostGIS.
4. **`travel_times` and the tier-2 stay-area optimizer interact badly at scale.** Tier 2 runs a full multi-day
   solve per candidate hotel, and each needs hotel↔stop travel times. With 20 hotels that's 20 extra matrix rows
   per day. Budget for it in the OSRM `/table` calls, or cap tier 2 at 10 hotels for v1.
5. **Verify-before-solve is the right ordering, but it's your main cost driver.** You verify the whole candidate
   set (4–6× days ≈ 20–30 places), not the ~15 that reach the plan. Consider verifying only candidates whose
   cached verification is stale *and* whose interest score puts them in contention — same correctness guarantee,
   roughly half the Places calls.
6. **Phase 4 before Phase 5/6 is the right call and the easiest to skip.** The checker is testable against
   hand-written broken plans with no pipeline at all. Build it when the spec says to; it's what makes every
   later phase measurable instead of vibes.
7. ✅ **The prototype and the spec disagreed on the frontend stack.** → React port at Phase 9.
8. **`cleanliness` is now an acknowledged gap** (decision 4). A request mentioning it falls through to the
   embedding over Wikivoyage prose. Don't fabricate a score to fill the hole; if it matters later, that's the
   argument for licensing a review source.

---

## Fastest path to Phase 1 green

Decisions are settled, so this is now unblocked end to end.

1. Install Python 3.12, `uv`, Docker Desktop + WSL2. Raise Docker's memory limit to ≥8GB.
2. Create the OpenRouter key with a credit limit and paste it into `.env`. That's the only key Phase 1 needs.
3. Start the three **[LEAD]** affiliate applications (Stay22, Viator, GetYourGuide) — do this today, they
   cost nothing to have waiting and they gate Phase 9.
4. Write `docker/postgres/Dockerfile`, `docker-compose.yml` (db + api), `pyproject.toml`, `config.py`,
   `.env.example`, and the Alembic scaffold with the extensions migration.
5. `docker compose up` → `/health` returns 200 against a migrated database → `pytest` passes empty.
   That's Phase 1 done.

Kick off the Geofabrik and Wikivoyage downloads in the background while you do step 4 — they're the long
poles for Phase 2 and neither needs an account.
