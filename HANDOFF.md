# Waypoint — session handoff

Refreshed 2026-11-09 after Phase 7 and the generality pass (PRs #19–#28). Read this first in a new
session, then `DECISIONS.md`, then the spec section for the phase you are starting.

---

## 1. Where things stand

**Phases 1–7 are complete and merged to `main`**, plus the `waypoint` evaluation arm and a pass
that removed New Orleans assumptions. Next is **Phase 8 — Verification layer** (§8).

| Phase | What exists | Key paths |
|---|---|---|
| 1 Foundation | Docker Compose, Postgres (pgvector + PostGIS), FastAPI `/health`, config, Alembic, tooling | `docker-compose.yml`, `backend/config.py`, `backend/api/` |
| 2 Data pipeline | Schema, OSM ingest (adult venues excluded), hours parser, aspects, Wikivoyage descriptions, embeddings, OSRM | `backend/pipeline/` |
| 3 Solvers | Itinerary routing (OR-Tools), greedy fallback, budget knapsack, stay-area, meal slots, chain | `backend/solvers/` |
| 4 Evaluation | Plan checker, 30-case dataset, runner with arms, fallback-rate report, CI workflow | `eval/`, `.github/workflows/ci.yml` |
| 5 Retrieval | Hybrid search, solver input builder, hand-labeled relevance set + scorer | `backend/retrieval/`, `eval/retrieval_eval.py` |
| 6 Agent harness | Gateway (retries, breaker, caching, per-trip cap), parsing, tools, loop, orchestrator | `backend/llm/gateway.py`, `backend/harness/` |
| 7 Jobs, API, streaming | Procrastinate worker, `POST/GET /trips`, SSE with `Last-Event-ID`, idempotency, the full degradation ladder | `backend/jobs/`, `backend/api/`, `backend/harness/relax.py`, `backend/breaker.py` |

**Spec done-when status:** phases 1–6 met theirs. Phase 7: `POST /trips` answers in ~23 ms and the
event stream shows stages completing; "killing the verification provider gives a degraded plan"
waits for Phase 8, which adds that provider (the same behaviour already works for OSRM, and the
breaker is ready for verification).

**First real evaluation:** the `waypoint` arm passed one case (`easy-weekend-solo`) with zero
violations, $0.1005. The plan was over-packed (§7, pacing).

**Tests:** 561 pass (`pytest`), plus ruff, strict mypy, import-linter, `alembic check`. CI runs them
on every PR and push to `main`. Migrations run to `0011`.

**Spend on the OpenRouter key: $0.505 of the $25 limit** (as of 2026-11-02).

**Local stack:** the dev database was on `0005` and the `api`/`worker` images were built before
#28. After pulling `main`: `docker compose run --rm migrate`, then rebuild and restart (§2).

---

## 2. Onboarding: how to run everything

### Prerequisites already set up on this machine
- Docker Desktop (WSL2, ~15GB RAM), `uv`, Git, `gh` (logged in as KylepKing with `repo` + `workflow`
  scopes), Node/pnpm (for Phase 9).
- `.env` exists (gitignored) with `OPENROUTER_API_KEY` filled. Template: `.env.example`. Unknown keys
  are ignored, so old ones (e.g. `DEFAULT_CITY`) are harmless.
- Raw data in `data/raw/` (gitignored): `louisiana-latest.osm.pbf`, the Wikivoyage dump, and
  `SNAPSHOT.md` (snapshot date **2026-10-13**). OSRM graph built in `data/osrm/`.
- New Orleans is loaded (1,240 places). It is the first **test** city, not a design target (§5).

### ⚠️ Run Python tools in the `dev` container, not on Windows
Windows Smart App Control blocks compiled Python modules and `.exe` shims on the host. Everything
runs in Docker:

```bash
docker compose up -d --wait db                       # database
docker compose --profile routing up -d --wait osrm   # walking-time router (needed by planning)
docker compose run --rm dev pytest -q                # tests (integration tests need db up)
docker compose run --rm dev ruff check .
docker compose run --rm dev ruff format .
docker compose run --rm dev mypy .
docker compose run --rm dev lint-imports
docker compose run --rm dev alembic check            # against the dev database: migrate it first
```

After changing `pyproject.toml`/`uv.lock` or app code the running services use:
`docker compose build api worker`, then `docker compose up -d --no-build api worker` from the main
checkout (the worker mounts `./data`, which lives only there, not in worktrees).

**The pre-commit hook runs in Docker:** `.githooks/pre-commit` (installed into the shared
`.git/hooks/`) runs ruff, ruff format, mypy and import-linter in the `dev` container, so Smart App
Control can't block it; it needs Docker running. It replaced the `pre-commit` framework, whose
launcher used the host's `.venv` Python and was refused; PRs #28 and #34 were committed with
`--no-verify` because of that, with the user's OK. Don't skip the hook without asking.

### Useful commands
```bash
# Plan a trip end to end (costs ~$0.10-0.15; capped at --max-cost-usd, default $1)
docker compose run --rm dev python -m backend.harness.run "Two nights in New Orleans from Nov 12 for two, live jazz, about $900"

# The same through the API and the worker (same cost; capped at LLM_TRIP_BUDGET_USD):
docker compose --profile routing up -d --wait
curl -s -X POST localhost:8000/trips -H "Content-Type: application/json" -d '{"request": "..."}'
curl -sN localhost:8000/trips/<trip_id>/events     # live stages, then `end`
curl -s localhost:8000/trips/<trip_id>             # the saved plan, with mode and fallbacks

# Free checks
docker compose run --rm dev python -m eval.retrieval_eval   # search quality (local model)
docker compose run --rm dev python -m eval.dataset validate
docker compose run --rm dev python -m eval.fallback_rate     # fallback rate by stage, saved trips

# Plan evaluation. Paid arms cost money: ask the user first, and cap the run.
docker compose run --rm dev python -m eval.run_eval --arms replay:eval/runs/<dir>      # free
docker compose run --rm --name waypoint-eval dev python -m eval.run_eval --arms waypoint --limit 1 --max-cost-usd 1
docker stop waypoint-eval   # the only reliable way to stop a run: stopping the client can leave it spending
docker compose run --rm dev python -m eval.run_eval --arms baseline --limit 3 --max-cost-usd 1
docker compose run --rm dev python -m eval.report eval/results/<run>   # charts: report.html (each run writes one)

# Rebuild a city's data (pipeline, in the worker container)
docker compose run --rm worker python -m backend.pipeline.ingest_osm new-orleans --snapshot-date 2026-10-13
docker compose run --rm worker python -m backend.pipeline.aspects new-orleans
docker compose run --rm worker python -m backend.pipeline.ingest_wikivoyage new-orleans   # LLM: ~$0.12
docker compose run --rm worker python -m backend.pipeline.embed new-orleans
docker compose run --rm osrm-prepare louisiana-latest
```

### Adding a city
Add a `CityDefinition` to `backend/pipeline/cities.py` (slug, country, IANA timezone, Geofabrik
extract, boundary, holiday subdivision), download its extract, run the pipeline above, and build its
OSRM graph. If its extract differs from the graph `OSRM_URL` serves (`OSRM_GRAPH`), run another
`osrm-routed` and add it to `OSRM_ROUTERS` (`{"graph": "url"}`); without a router the city still
plans, with estimated walking times (degraded).

### Containers (docker-compose.yml)
`db` (host port **5433**; a native Windows Postgres holds 5432) · `migrate` (one-shot
`alembic upgrade head`) · `api` (port 8000) · `osrm` (profile `routing`, port 5000, graph from
`OSRM_GRAPH`) · `worker` (Procrastinate, 2 replicas; the same image runs the pipeline CLIs via `run`)
· `dev` (profile `tools`) · `osrm-prepare` (one-shot).

---

## 3. Architecture map

```
POST /trips ─► trips row + Procrastinate job ─► worker: jobs/tasks.plan_trip
  harness/orchestrator.plan_request (time budget: 90% of JOB_TIMEOUT_SECONDS)
    parse    constraints.parse_request (LLM, strict JSON; else a clarifying question)
             └ model down ─► basic mode (one cheap call, BASIC_NOTICE on top)
    resolve  city + named places (spelling, then meaning)
    retrieve loop.run_loop: search_places / get_place_details / solve_itinerary
             └ loop fails or no plan ─► deterministic retrieval (degraded)
    improve  relax.py: thin pool ─► one broad search; infeasible ─► relax lowest-priority constraint
    solve    candidates.build (walking times per city graph; OSRM down ─► estimates, degraded)
             ─► solvers/chain: budget ─► stay area ─► routing (greedy fallback, degraded)
    explain  LLM (or a template when it fails or time is short)
  ─► trips / trip_days / trip_stops / trip_events (NOTIFY ─► SSE) / llm_calls / fallbacks
```

| Module | Role |
|---|---|
| `backend/config.py` | Every env var, validated at startup. Nothing else reads `os.environ`. |
| `backend/breaker.py` | The circuit breaker: one per dependency per process (LLM, each OSRM router). |
| `backend/llm/gateway.py` | **Only** module that calls a model: batch path + `Gateway.chat` (retries, breaker, caching, per-trip `Ledger`). |
| `backend/harness/` | Parsing, tools, loop, orchestrator, `relax.py`, prompts (`prompts/*.md`, versioned and recorded per trip). Nothing imports the harness except jobs. |
| `backend/jobs/` | Procrastinate app, the planning task, what a job writes (`store.py`). |
| `backend/api/` | `POST /trips`, `GET /trips/{id}`, SSE events. Never imports the solvers, even indirectly. |
| `backend/retrieval/` | `queries.py`, `repository.py` (all retrieval SQL), `candidates.py` (solver input, walking estimates). |
| `backend/solvers/` | Pure: no DB/LLM/network (enforced). `models.py` is the contract. |
| `backend/pipeline/` | Offline CLIs and city definitions; `matrix.py` routes each city by its own graph. |
| `eval/` | Checker, plan format, dataset, arms (`baseline`, `baseline_rag`, `waypoint`, `replay`), runner, retrieval eval, fallback rate. |

---

## 4. Decisions (full rationale in DECISIONS.md)

1. Demo now, product later. 2. Local embeddings bge-base (English), 768 dims. 3. City #1 New
Orleans. 4. No Yelp; aspects computed in PostGIS. 5. Models via OpenRouter: `anthropic/claude-opus-5`
primary, `anthropic/claude-haiku-4.5` cheap. 6. React frontend at Phase 9. 7. CARTO tiles for dev.
8. Uncovered cities get an on-demand build (Phase 8b); opening hours from OSM, then a web search via
the Phase 8 extractor. 9. Currency: destination prices plus the home-currency equivalent; money
becomes minor units + ISO 4217. **Done** (9.1-9.3): `backend/money.py` (CLDR via Babel),
`cities.currency`, budget amount + currency (`currency` fallback when it can't be converted);
`backend/rates.py` (daily ExchangeRate-API table in `exchange_rates`, prices converted into the
budget's currency, `trips.fx_rate_date`); `backend/api/currency.py` (home currency: chosen > cookie >
Accept-Language region > `EDGE_COUNTRY_HEADER` > language; remembered in the
`waypoint_home_currency` cookie) and `MoneyView` amounts ("€24.00 (≈ $26)") on budgets, stop and
hotel prices, with a `rates` note (date + "Rates By Exchange Rate API" link, required by its terms)
whenever an equivalent is shown. **The frontend (Phase 9) must render that attribution link** next
to converted amounts. Eval keeps its own USD-cents format (dataset and stored plans) until it is
migrated separately.

**10. Multi-city and multi-country trips — PROPOSED, questions answered.** Trips as ordered legs
(city, dates, hotel each), up to 5 legs and 21 nights; unspecified nights → ask, suggesting a split
by city popularity; ground and air transfers with estimated durations and prices from free sources
(no Google Flights scraping); a budget per leg, or the planner shares it out; multilingual search is
a separate decision. Scheduled after decision 9 and Phase 8b. Until then,
follow its "rules for code written before this lands".

---

## 5. Working with this user (preferences learned)

- **Build for any trip, anywhere, and later multi-city and multi-country.** New Orleans is only the
  first test city. Tests use invented cities ("Testville", "Lakeside"). Keep city specifics in
  data/config, and timezone, holidays, routing and currency per city. Flag anything that would block
  multi-city trips.
- **Break work into parts, one PR each, against `main`.** Don't stack PRs. The user squash-merges.
- **Limit LLM spend and report it.** Fakes in tests; at most one capped real run when a phase needs
  it; report the exact cost from the ledger and the key's usage (`GET
  https://openrouter.ai/api/v1/key`; its counter lags a few minutes). Ask before paid evaluation
  runs.
- Wants plain explanations and short status updates; makes the product decisions (meal slots,
  currency, on-demand cities, multi-city).

---

## 6. Gotchas

- **Shell quoting**: bash heredocs with apostrophes break in this Git Bash. Write commit messages,
  PR bodies and scripts with the Write tool, then `git commit -F` / `gh pr create --body-file`.
- **`\uXXXX` escapes** get mangled by sed and the Edit tool; use Python's `\N{...}` names.
- **Git Bash path conversion**: container paths need `MSYS_NO_PATHCONV=1`.
- Integration tests silently **skip** without `db` up; check for "N skipped".
- Tests build their own throwaway `waypoint_test` database. `alembic check` runs against the dev
  database, so migrate it first, or check on a scratch database.
- Mixing paths from different test folders in one `pytest` call can skip `tests/integration/conftest.py`
  ("fixture 'conn' not found"); run the full suite or one folder.
- OSRM snaps any coordinate to its own graph's roads: a city outside the graph gets wrong times,
  not an error. That's why routing is per city graph (`cities.routing_graph`).
- `pgvector` filtered HNSW search needs `SET LOCAL hnsw.iterative_scan` (done in the repository).
- OR-Tools holds the GIL: threads don't parallelize solves.

---

## 7. Known issues and follow-ups

| Issue | Where it shows | Notes |
|---|---|---|
| **Opening-hours coverage 31%** | Places with no OSM hours (City Park, many jazz clubs) are never recommended | Phase 8 verification can fill hours |
| **No prices** in OSM | The budget constrains only the hotel; stop costs are unverified | Decision 9 and a price source |
| **Pacing** | The first real run: 9–10 stops a day, ~3 h walking on day one, a bar at 9 a.m. | The checker doesn't score it, so pass rates flatter plans. Consider pacing limits and checker rules |
| **English only** | bge-base-en embeddings, English Wikivoyage, English name rules | Blocks non-English cities; a separate change to decision 2, before the first non-English city |
| **One evaluation city** | All 30 cases and the relevance set are New Orleans | Add a second city, ideally outside the US |
| Weak search for generic text | "cocktail bar" nDCG 0.44, "things for kids" 0.62 | OSM-only descriptions give embeddings little |
| Chain branches crowd results | "beignets and coffee" has 6 repeats in its top 10 | Collapse same-name hits |
| CI doesn't run the eval suite | Needs a loaded city + LLM key | Rebuild a city in CI vs a self-hosted runner |
| Model choice | Haiku 5.5 is ~1/10th of Haiku 4.5's price and supports batch | A decision-5 change; matters for Phase 8 volume |
| Map tiles licence | CARTO is dev-only | Pick a provider before any public launch (decision 7) |

---

## 8. Next: Phase 8 — Verification layer (suggested parts)

Spec ("Verification layer and security"): a provider interface with two implementations, the
isolated schema-constrained extractor, the reconciler writing `opening_hours_exceptions`,
corroboration rules, caching and concurrency limits. Done when: a seeded page containing an
injection string produces a valid `Finding` or nothing, and never changes anything outside the
allowed fields. Also closes Phase 7's "kill the verification provider → degraded" criterion.

Suggested split (one PR each; numbered 8.x so they don't clash with the spec's Phase 8b):
- **8.1 (done in its PR)** `backend/llm/extraction.py`: `extract(page, PlaceRef, llm, ledger) ->
  Extraction(finding | None, discarded)`. One cheap-model call with no tools, a strict `Finding`
  schema (plus `instructions_found`), the page framed by a random per-call marker, discard rather
  than repair, and the evidence quote must be in the page. Injection tests in
  `tests/test_extraction.py`; an import-linter contract keeps `backend.llm` away from all data.
- **8.2 (done in its PR)** `backend/verification/`: `VerificationProvider.check(place, on, ledger)
  -> list[Evidence]` (finding + source URL, domain and kind: own_site / places_api / web).
  `PlacesProvider` (Google Places Text Search near the place; same place only within 250 m and a
  matching name; status and hours mapped directly, no model), `WebProvider` (own site, then Tavily
  or Brave results, max 3 pages, each through the extractor, one finding per domain; fetches only
  http(s) URLs resolving to public addresses, redirects included), `NoopProvider`. `Verifier` adds
  the concurrency cap, a per-process cache by provider, place and date with a TTL, a breaker and
  a run deadline; places it couldn't check come back as `unverified`. `provider_from_settings`
  raises `ProviderNotConfigured` without the needed key. `.env` uses `VERIFICATION_PROVIDER=web`
  with Tavily (key set); a Google Places key is still being obtained.
- **8.3 (done in its PR)** `reconcile(conn, evidence, candidates=, dates=) -> Reconciliation`:
  evidence for places outside the candidate set or the DB is rejected unlogged; every other
  finding goes to `verifications` with `applied`. High-confidence own-site evidence decides alone;
  otherwise a closure or new hours need two non-low sources on different domains, uncontested by
  an independent "open". Applied changes are `opening_hours_exceptions` rows (source
  `verification`) on the trip dates only; new hours touch only the weekdays they list. Weaker
  evidence is a flag code (`may_be_closed`, `hours_may_have_changed`) with source URLs. Per place
  state: closed / changed / verified / flagged / unconfirmed. `PlaceRepository.hours` now keeps
  only the most trusted source per date (manual > verification > osm).
- **8.4 (done in its PR)** `backend/harness/verify.py` `VerifyStage` runs before every solve
  (`TripState.before_solve`, not an agent tool): it checks the pool's stops not yet checked (named
  places first, at most `VERIFY_MAX_PLACES`=20 per trip, one round within
  `VERIFY_DEADLINE_SECONDS`=30 or the trip's remaining budget), then reconciles. Each planned stop
  gets a `StopCheck` (checked, verified, flag, sources) in `TripOutcome.checks`, saved to
  `trip_stops.verified/flag/flag_sources` (migration 0007) and returned by the API. A planned stop
  that couldn't be checked degrades the trip with fallback `verification`. Explain prompt v5 gets
  `live_checks`. The worker shares one breaker per provider and one `EvidenceCache`; each trip
  builds its provider on its own `RecordingLLM` (now thread-safe) so extraction spend is recorded.
  `VERIFICATION_PROVIDER` defaults to `web`. Eval arms pass no stage (verification left out).

Keep it city- and language-agnostic: providers take a place (name, coordinates, city, country), never
a New Orleans assumption, and dates are evaluated in the place's city timezone. Decision 9
(currency) is done; then Phase 8b (below), Phase 9 (frontend) and Phase 10 (results).

### Phase 8b: on-demand cities (decision 8)

- **8b.1 (done in its PR)** `backend/pipeline/on_demand.py`: `geocode` (Nominatim, settlements
  only, with the OSM id) -> timezone offline (`timezonefinder`) -> Overpass places and street lines
  (tries `OVERPASS_URLS` in order: public servers are often at capacity) -> the curated loader,
  hours parser, tag descriptions, aspects and embeddings. `cities.kind` ('curated' | 'on_demand')
  and `cities.osm_ref` (migration 0010); no routing graph, so walking times are estimated. CLI:
  `python -m backend.pipeline.on_demand "Lisbon, Portugal"` (no model calls). The loader's staging
  tables are now dropped after use, and `build_hours` copes with countries the holidays package
  lacks. Live check 2026-11-17: Nominatim worked; all three Overpass servers were at capacity.
- **8b.2 (done in its PR)** `backend/harness/cities.py` `OnDemandCities.resolve`: geocode the
  traveler's words; ask (status clarify) when a second result is of similar standing and 50+ km
  away, or when nothing matches; reuse a loaded city with the same `osm_ref` or whose bbox holds the
  place (so curated cities need no `osm_ref` backfill); else build and commit. A failed build means
  basic mode. "building" events (migration 0011). The job's timeout grows by
  `ON_DEMAND_BUILD_SECONDS` (900; network gets 70%), and the planning budget restarts after a
  build. Overpass: one more round after `OVERPASS_RETRY_SECONDS` when all servers are busy; the
  street-lines query is skipped if a full timeout won't fit. Live fetch 2026-11-17: Lisbon, 5,553
  places (1,585 with hours) and ~41k features in 400 s from public Overpass.
- **8b.3 (done in its PR)** `backend/pipeline/wikivoyage_api.py`: the city's English Wikivoyage
  article (the Wikivoyage sitelink of the Wikidata item OSM gives the city; when Wikidata is lagged,
  which is common, or has no link, an article of that name about the same item or within 30 km),
  then its district subpages (at most 40 pages). Listings are parsed and matched by the same code as
  the dump, now also by Wikidata item (a listing's `wikidata=` and a place's OSM `wikidata` tag).
  A matched listing becomes the place's description as written, with no model call: CC BY-SA, so
  the page URL is kept in `description_source_url`, and `description_retrieved_at` (migration 0012)
  records when it was fetched (decision 11). Optional: no article, Wikimedia down or rate-limiting
  (429 / maxlag get one retry after the pause asked for, at most 15 s), or no time left means tag
  descriptions only. `API_CONTACT` (a URL or email) is added to the User-Agent when set; Nominatim
  and Wikimedia ask for one, and Wikimedia rate-limits anonymous clients harder, so set it before
  production. Live read 2026-11-17: Lisbon 7 pages / 213 listings, Kyoto 6 / 252, Sintra 1 / 24,
  Torshavn 1 / 27, about 2 s each. **The frontend (Phase 9) must show the Wikivoyage link and
  licence wherever it shows such a description.**
- **8b.4 (done in its PR)** Estimated walking times, labeled rather than degraded. A city built
  on demand has no walking graph, and `ensure_walking_times` used to report that as an OSRM failure,
  so every such trip came out "degraded: the routing service is unavailable". Now graph-less places
  are skipped there; `candidates.build` estimates their missing pairs (straight-line x 1.3, user
  decision 2026-11-17) and sets `SolverInput.travel_unrouted`; the orchestrator records
  `walking_estimate` ("no_route_data", or "routing_unavailable" when OSRM is down, which still
  degrades) and the trip keeps mode full. `trips.walking_times` ('real' | 'estimated', migration
  0013) and `TripView.walking_times` carry it; explain prompt v7 says why times are estimates.
  Estimates are never stored in `travel_times`, so the eval checker reports those legs as
  unverified, not checked.
- **8b.5 (done in its PR)** Hours for places OSM has none for. Retrieval in an on-demand city now
  offers places without hours. `VerifyStage` looks them up with the other stops (same cap and
  deadline), telling the provider hours are needed (`PlaceToCheck.needs_hours`; the web provider
  keeps reading until two sites give hours, or the venue's own site does with high confidence). The
  reconciler keeps corroborated hours as the place's weekly `opening_hours` (new `source`
  'verification' and `verification_id`, migration 0014), only for places with no hours at all;
  `PlaceRepository.hours` prefers them over OSM rows, and a rebuild only replaces 'osm' rows. Google
  Places hours apply to the trip's dates only. `places.hours_checked_at` stops a fruitless lookup
  from being repeated for `HOURS_LOOKUP_RETRY_DAYS` (30). Anything still without hours gets typical
  hours for its category (`retrieval/typical_hours.py`, user decision 2026-11-17) and the flag
  `hours_unconfirmed` (trip_stops, API, explain prompt v8); typical hours are never stored, so the
  eval checker reports those stops as unverified.

### Phase 9: frontend (decision 6)

`frontend/`: React + Vite + TypeScript + Tailwind v4, TanStack Query; lucide-react icons and
self-hosted fonts (@fontsource) instead of the prototype's CDNs. Node runs fine on the Windows host
(Smart App Control allowed esbuild), so no container: `pnpm --dir frontend install`, then
`pnpm --dir frontend dev` (port 5173; `/api` is proxied to the FastAPI server, `VITE_API_TARGET`,
default http://127.0.0.1:8000, so the home-currency cookie works without CORS). CI builds it (job
`frontend`).

- **9.1 (done in its PR)** Scaffold, design tokens from `index.html`, top bar, request screen
  (free text, examples, guarantees reworded honestly for on-demand cities; no city selector, since
  any city can be planned). Submits `POST /trips` with an Idempotency-Key per version of the text.
- **9.2** Progress screen: `GET /trips/{id}/events` (SSE) as the stage checklist, `building` included.
- **9.3** Result screen: day tabs, stops with times and walks, flags (`hours_unconfirmed`, ...),
  mode banners (degraded, basic, infeasible, clarify), money with the rates attribution link,
  walking-time estimate label, Wikivoyage attribution.
- **9.4 (done in its PR)** MapLibre map beside the itinerary (above it on phones), loaded lazily:
  the day's hotel and numbered stops (hover links list and pins), the visiting order as a dashed
  line (straight segments, not streets), and a ten-minute walk ring around the hotel. The solver's
  stay area isn't in the API, so it isn't drawn. Tiles: `frontend/src/map/basemap.ts`, from
  `VITE_MAP_TILE_URL` / `VITE_MAP_TILE_ATTRIBUTION`; default OSM's own tiles (CARTO now needs a key;
  decision 7 update). Pick a provider before launch.
  CARTO cap (user decision 2026-11-21: 980,000 of the 1M free requests a month): browsers count
  requests to CARTO and report them (`POST /map/usage`, `map_usage`, migration 0016); maps ask
  `GET /map/allowance` first and draw without a basemap once the month reaches
  `MAP_TILE_MONTHLY_LIMIT`. Cached tiles count too, so the count errs high; if the API can't be
  reached the basemap is skipped, so the cap holds.
- **9.5 deferred** (user, 2026-11-21): Stay22's sign-up asks for a website URL, and there's no
  domain or hosting yet. Plan when it's picked up: one Allez "roam" link per trip (hotel lat/lng,
  dates, adults, a campaign label) as a plain link, not the widget (no cookies on our site), with a
  commission disclosure beside it; hidden in basic mode and without `VITE_STAY22_AID`.

### Phase 10: results and polish

- **10.1 (done)** `baseline_rag` arm: Waypoint's retrieval, then one model call; no solver.
- **10.2 (done)** `eval/report.py`: report.html with charts for every run.
- **10.3 (done)** Runner: per-case time budget, live progress, results written per case, run time
  cap, `--name waypoint-eval` so `docker stop` really stops it. A small 3x3 run (cancelled) and one
  rerun cost ~$0.92 together.
- **10.4 (done in its PR)** README rewritten (frontend, on-demand cities, costs, eval), `CREDITS.md`
  (every data source and licence, and where the app shows each attribution), `docs/demo-script.md`.
- **Left: the full three-arm run over all 30 cases**, which the user saved for the end of Phase 10
  (estimate ~$6-8; cap it at $10 and ask first), then put its numbers and `report.html` in the
  results write-up.

### Later: keep what trips learn (decision 11, proposed)

The user wants research a trip pays for to build the catalogue, so Waypoint gets faster and cheaper
as it's used: corroborated hours and closures from live checks become the place's own facts (with
provenance and an expiry), looked-up hours (8b.4) are saved (Wikivoyage text already is, 8b.3), the
evidence cache survives restarts, and often-asked on-demand cities are promoted to curated. Until
then, keep provenance on everything gathered and never keep research only in memory.

---

## 9. Repo hygiene

- Remote branches from merged PRs still exist on GitHub (`ci-workflow`, `decision-on-demand-cities`,
  `phase-3-solvers` … `phase-7b-api`, `claude/generality-routing`). Safe to delete.
- The main checkout is on the old `phase-7b-api` branch; switch it to `main` and pull.
- Scratch scripts live in the session scratchpad, not the repo. `eval/results/` is gitignored.
