# Waypoint — locked decisions

Decisions that shape the schema, the Docker files, or the licence footing. Recorded with rationale so a
future change is a deliberate reversal rather than a rediscovery.

Decided 2026-09-29. Supersedes §0 of `SETUP-CHECKLIST.md`. Decision 5 revised 2026-10-13 (OpenRouter).
Decisions 8 and 9 added 2026-10-20 (on-demand cities, currency).
Decision 8 step 2 settled 2026-10-27 (where on-demand cities get opening hours).
Decision 10 proposed 2026-11-09 (multi-city and multi-country trips); the user answered its open
questions the same day. Decision 13 proposed 2026-11-23 (how multi-city trips are built, and a review
of the backend).

| # | Decision | Choice |
|---|---|---|
| 1 | Positioning | Demo now, product later — architecture kept swappable |
| 2 | Embeddings | Local `sentence-transformers` / `BAAI/bge-base-en-v1.5`, **768 dims** |
| 3 | City #1 | New Orleans (Louisiana extract) |
| 4 | Aspect data | Wikivoyage prose + OSM tags only — **no Yelp** |
| 5 | Models | `anthropic/claude-opus-5` primary, `anthropic/claude-haiku-4.5` for extraction — **via OpenRouter** |
| 6 | Frontend | Port `index.html` to React + Vite + Tailwind + TanStack Query |
| 7 | Map tiles | CARTO for dev, behind `VITE_MAP_TILE_URL`; provider chosen at launch |
| 8 | Uncovered cities | Built on demand from online sources, then planned by the same pipeline; walking times are straight-line estimates, labeled as such; paid lookups capped |
| 9 | Currency | Prices in the destination's currency, plus the equivalent in the user's home currency, detected from their region |
| 10 | Multi-city trips | **Proposed, questions answered:** a trip is an ordered list of legs (city, dates, hotel each), up to 5 legs and 21 nights, with estimated ground and air transfers (durations and prices). A country or region request gets a quick broad plan first (cities, nights, transfers, rough budget per leg, led by web research), then a "Build full itinerary" step that builds and plans each city |
| 11 | Learning catalogue | **Proposed:** research a trip pays for (verified hours, closures, looked-up hours, descriptions) is saved with provenance and an expiry, so travelers build the catalogue and later trips are faster and cheaper |
| 12 | Dev portal | **Proposed:** an admin-only portal behind sign-in: cities by country with their data quality, a leaderboard of the most-planned cities, batch builds of up to 10 cities in parallel with live progress, and costs by week, month and year with live key balances |
| 13 | Building multi-city trips | **Built (PR #69), mostly:** decision 10 built as one job per leg (planned in parallel, joined at the end), per-date day windows, estimated transfers kept as research, suggested cities for open slots without building them, a per-leg spend cap, per-leg degradation; single-city trips become one leg with no change in behaviour. With a backend review and AI/ML improvements, cost first. Full plan: `docs/multi-city-plan.md` |

---

## 1. Positioning — demo now, product later

Build the full pipeline to prove the architecture, but keep every data source and vendor behind an
interface so nothing has to be unpicked later.

**Consequence:** combined with decision 4, Waypoint's **data licensing is already commercially clean** —
OSM (ODbL, attribution) and Wikivoyage (CC BY-SA, attribution + share-alike) are both fine for a product.
The only non-commercial thing left in the stack is CARTO tiles, and that's a one-line env swap (decision 7).
So you get the demo timeline without accruing a licensing debt. That was not true of the spec as written.

---

## 2. Embeddings — local bge-base, 768 dims

`BAAI/bge-base-en-v1.5` via `sentence-transformers`. Free, no vendor, no key, no network call in the
ingest path, runs on CPU in seconds at our row count.

**Schema change from the spec:**

```diff
-  embedding vector(1536),
+  embedding vector(768),
```

**Notes:**
- Keep `embedding_model` and `embedded_at` populated per row exactly as the spec says. That is what makes a
  future re-embed survivable — you can backfill incrementally and query by model.
- bge models want a query prefix at retrieval time (`"Represent this sentence for searching relevant
  passages: "`) but **no prefix** when embedding the stored documents. Getting this backwards silently
  degrades retrieval quality with no error. Encode it in `retrieval/queries.py`, not at call sites.
- Adds ~400MB (torch + model weights) to the worker image. Put `sentence-transformers` in the `pipeline`
  dependency group so the **api** image stays slim — the api never embeds anything.
- Cache query embeddings by text hash as the spec requires; with a local model this is a latency
  optimization rather than a cost one, but it still matters for the 90-second wall-clock cap.

---

## 3. City #1 — New Orleans

Geofabrik `north-america/us/louisiana-latest.osm.pbf`. Already the prototype's demo city, dense and
walkable, strong Wikivoyage coverage, and the food/music angle matches the spec's own example queries.

`cities` row: timezone `America/Chicago`, `snapshot_date` = the date you download the extract.

---

## 4. Aspect data — Wikivoyage + OSM only, and mostly computed

No Yelp. This drops a 5GB download, a licence acceptance, a fuzzy name+location entity-matching stage, and
a batch LLM pass over millions of reviews.

### Why this is stronger than it looks

Three of the spec's four aspects are **better computed from geometry than extracted from review text**,
because geometry is objective and reviews are noisy about exactly these things:

| Aspect | Source | How |
|---|---|---|
| `walkability` | Computed (PostGIS) | Count of all OSM POI nodes within 400m, plus footway/pedestrian way length within 300m. Normalized to a −1..1 percentile within the city. |
| `noise` | Computed (PostGIS) | Distance to the nearest `highway` in {motorway, trunk, primary, secondary}, plus count of `amenity` in {bar, pub, nightclub} within 150m. Inverted so quiet is positive. |
| `value` | Computed (SQL) | `price_cents` percentile within `(city_id, category)`. Reviews conflate value with quality; a price percentile does not. |
| `cleanliness` | **Dropped for v1** | Genuinely needs review text. Not derivable from OSM or Wikivoyage. Documented as a known gap rather than faked. |

This makes `place_aspects` **deterministic and reproducible**, which is a direct win for the evaluation
harness — an aspect score can't drift between runs, so a retrieval-quality regression is attributable to
retrieval rather than to a re-extraction.

### Schema change from the spec

`review_count` no longer means anything, and the aspect enum loses a member:

```diff
 CREATE TABLE place_aspects (
   id uuid PRIMARY KEY,
   place_id uuid NOT NULL REFERENCES places(id) ON DELETE CASCADE,
-  aspect text NOT NULL,                -- noise | cleanliness | walkability | value
+  aspect text NOT NULL,                -- noise | walkability | value
   score real NOT NULL,                 -- -1.0 to 1.0
-  review_count int NOT NULL,
+  source text NOT NULL,                -- computed | prose
+  sample_size int,                     -- nullable; POI/way count behind a computed score
   UNIQUE (place_id, aspect)
 );
```

### Consequence for Phase 2 — a real scope change

`pipeline/ingest_osm.py` as specced extracts only the four place categories. Computed aspects need two
things it would otherwise throw away:

1. **All OSM POI nodes** in the bbox (not just our four categories) — for walkability density
2. **Road and footway geometry** for the `highway` tags listed above — for noise and walkability

So `ingest_osm.py` needs a second retained layer, e.g. an `osm_features` table with
`geography(GEOMETRY, 4326)` + a `kind` column + a GiST index, written during the same pass. Then
`pipeline/aspects.py` becomes **pure SQL over PostGIS** instead of an LLM batch job.

Net effect on Phase 2: one extra ingest layer and a SQL file, in exchange for dropping the Yelp download,
the entity matcher, and the batch LLM pass. Meaningfully less work overall, and less that can go wrong.

### Consequence for retrieval

The spec's advice still holds — filter on aspect score rather than hoping the embedding captures "quiet" —
and now the filter is on an objective number. But with `cleanliness` gone, any user request about
cleanliness falls through to the embedding over Wikivoyage prose. Accept it; don't fabricate a score.

`interests` and subjective preferences beyond these three aspects are the embedding's job, which is what
the spec intended anyway.

---

## 5. Models — Opus 5 primary, Haiku 4.5 for extraction, via OpenRouter

Revised 2026-10-13: the models are unchanged, but they are now reached through **OpenRouter** rather than
the Anthropic API directly. One key (`OPENROUTER_API_KEY`), one base URL (`LLM_BASE_URL`).

| Role | Model (OpenRouter slug) | Where |
|---|---|---|
| Constraint parsing, agent tool loop, explanation render | `anthropic/claude-opus-5` | `harness/`, `llm/gateway.py` |
| Isolated verification extractor | `anthropic/claude-haiku-4.5` | `llm/extraction.py` |
| Wikivoyage prose → clean per-place `description` | `anthropic/claude-haiku-4.5` (direct; it has no batch endpoint) | `pipeline/ingest_wikivoyage.py` |

**What the switch changes:**
- **Slugs are not Anthropic model IDs.** They carry a vendor prefix and use a dot in the version:
  `anthropic/claude-haiku-4.5`, not `claude-haiku-4-5`. The old IDs 404 on OpenRouter.
- **The wire format is OpenAI-style Chat Completions** (`POST {LLM_BASE_URL}/chat/completions`), not the
  Anthropic Messages API. `llm/gateway.py` talks to it with the `openai` SDK pointed at `LLM_BASE_URL` (or
  plain `httpx`) — the `anthropic` SDK is not a dependency. Tool definitions, tool-call messages and the
  usage block all follow the OpenAI shapes.
- **Pin the upstream.** OpenRouter may serve an Anthropic model from Anthropic, Bedrock or Vertex. Send
  `provider: {only: ["anthropic"]}` (driven by `OPENROUTER_PROVIDER_ONLY`) so behaviour, caching and eval
  results don't vary with routing.
- This keeps decision 1 intact: the gateway is still the only module that knows the vendor, and
  `LLM_PROVIDER` leaves room for a direct-Anthropic implementation later.

**Notes:**
- Opus 5 calls: tune thinking depth with OpenRouter's unified `reasoning: {effort: ...}` parameter. The
  native Anthropic fields (`thinking`, `output_config`) belong to the Messages API and are not what this
  endpoint takes. Don't send `temperature`, `top_p` or `top_k` to Opus 5 — OpenRouter's catalogue does not
  list them as supported for it.
- Haiku 4.5: the extractor needs no thinking at all — it's schema-constrained extraction. Omit `reasoning`.
- The verification extractor is the **highest-volume call in the system** (20–30 pages per request, per
  decision in the spec to verify the whole candidate set). Haiku there is the single biggest cost lever
  you have.
- **Prompt caching** on the agent loop: the tool schemas and system prompt never change between requests,
  so cache that prefix and keep per-request content after the last breakpoint. Through OpenRouter that is a
  `cache_control: {type: "ephemeral"}` marker on the content block that ends the stable prefix. Verify it's
  working via `usage.prompt_tokens_details.cached_tokens` — if that's zero across runs, something volatile
  leaked into the prefix (or the request was routed to a different upstream; see the pin above).
- The offline Wikivoyage description pass goes through OpenRouter's **Batch API** at 50% of the normal
  price. It's an offline CLI, so latency is irrelevant and there is no reason to pay full price.
  Verified against OpenRouter's batch docs on 2026-10-15: `POST /api/v1/batches` with
  `{endpoint: "/v1/chat/completions", model, provider, requests: [{custom_id, body}]}` (`requests` must be
  serialized last), poll `GET /api/v1/batches/:id` until a terminal status, and read `results` inline.
  The request names the **plain** model slug; the `:batch` entries in the model catalogue are the
  endpoints the batch runs on, not slugs to send. Artifacts are deleted after 30 days.
  **But Haiku 4.5 has no batch endpoint**, despite its catalogue entry. Submitting returns 400
  "does not have a :batch endpoint" (checked 2026-10-15; Haiku 5.5 and Opus 5 do have one). The gateway
  falls back to direct requests at full price, which for New Orleans was 233 descriptions for
  **$0.12**, so the discount isn't worth chasing at this size. Switching the cheap model to Haiku 5.5
  would restore it, and Haiku 5.5 is listed at a tenth of Haiku 4.5's price, but that is a change to this
  decision, not made here.
- Structured output: `response_format: {type: "json_schema", json_schema: {strict: true, schema: ...}}`,
  and `strict: true` on tool (function) definitions. Don't use assistant prefill to force JSON shape.
- **Budget:** each response's `usage` block reports the call's `cost` in USD — that is what
  `LLM_MONTHLY_BUDGET_USD` accumulates. OpenRouter is prepaid: an exhausted balance or per-key limit comes
  back as **HTTP 402**, which the gateway must treat as non-retryable and must not count toward the
  circuit breaker's "dependency is down" logic.

---

## 6. Frontend — port to React + Vite

`index.html` stays in the repo as the **visual specification**, not as shipped code. Port at Phase 9.

Port order that avoids visual drift:
1. Lift the design tokens first — the type scale (Fraunces / Instrument Sans / JetBrains Mono) and the warm
   palette — into Tailwind v4 CSS theme vars, before any component exists.
2. Self-host the three fonts rather than the Google CDN link.
3. Then the three screens: request → progress → result.

The prototype's MapLibre pin/popup code is worth lifting close to verbatim; it's the part where a rewrite
buys nothing.

---

## 7. Map tiles — CARTO for dev, decided at launch

Keep the prototype's CARTO raster tiles through Phase 9. Both the URL and the attribution string go behind
`VITE_MAP_TILE_URL` / `VITE_MAP_TILE_ATTRIBUTION` so switching providers is an env change, not a code
change.

**This is the one open licensing item.** Before any public launch, pick MapTiler (easiest), Protomaps
(cheapest, self-hosted pmtiles), or Stadia. Note that a vector-tile provider means rewriting the
prototype's raster `style` block — so keep that block isolated in one module.

**Update 2026-11-18 (Phase 9.4):** CARTO's free basemaps now need an API key (tiles without one
carry an "API KEY REQUIRED" watermark), so the development default is OpenStreetMap's own raster
tiles, which allow light use like this under their tile policy but not a public site. The style
lives in `frontend/src/map/basemap.ts`, and a provider is still an env change. The launch decision
above is unchanged.

---

## 8. Uncovered cities — built on demand, not basic mode

Waypoint should plan a trip anywhere, not only in the curated cities. Decided 2026-10-20.

Three kinds of city, from best data to least:

| | Curated city | On-demand city | Basic mode |
|---|---|---|---|
| How it gets data | Offline pipeline: OSM extract, Wikivoyage, OSRM graph (Phase 2) | Built during the first request for it, from online sources (below) | None |
| Opening hours | OSM, checked live before solving (Phase 8) | OSM first, then a web search for the shortlist (Phase 8 extractor); Google Places off by default | Not checked |
| Walking times | Real, from our OSRM graph | **Straight-line estimates, labeled as estimates** | Not checked |
| Solver, budget, checker | Yes | Yes | No |
| When | Default | The city isn't curated | Even the on-demand build failed |

So a request for an uncovered city no longer drops straight to basic mode. It gets a lightweight version
of the city built on the spot, and then the normal pipeline plans it. Basic mode stays as the last
resort on the degradation ladder.

### The on-demand build

1. **Places**: OpenStreetMap's live query service (Overpass) for the trip's area, run through the
   same category rules and hours parser as the curated pipeline (`pipeline/osm_tags.py`,
   `pipeline/parse_hours.py`), plus the city's Wikivoyage page through the Wikivoyage API.
2. **Fill gaps online**, in this order (user decision, 2026-10-27):
   1. **OSM hours** from the Overpass pull in step 1, through `pipeline/parse_hours.py`. Free, and
      tried for every place.
   2. **LLM web search for the shortlist only**: once retrieval has narrowed to the candidates
      likely to be planned (roughly 20–30), look up hours and status for the ones OSM left blank.
      Pages go through the Phase 8 isolated extractor, never straight into the prompt.
   3. **Google Places is off by default.** When it is enabled, it is a provider like the others and
      stays under the lookup caps below.
   A place none of these can confirm is kept but marked unverified, the same as at the lookup cap.
   **It is planned at typical hours for its kind of place, and every such stop is flagged
   `hours_unconfirmed`** (user decision, 2026-11-17, over leaving such places out). The windows are
   deliberately narrow (attractions 10:00-17:00; restaurants 12:00-14:30 and 19:00-21:30; venues
   19:00-23:00, every day: `retrieval/typical_hours.py`), are an assumption for that plan only,
   never stored as the place's hours, and the explanation tells the traveler to check those stops.
   Hours a lookup corroborates are kept as the place's own weekly hours (decision 11); a lookup that
   finds nothing is remembered, and the place isn't looked up again for 30 days
   (`HOURS_LOOKUP_RETRY_DAYS`). Google Places hours are applied to the trip's dates only, never
   kept, as its terms require.
3. **Walking times**: estimated from straight-line distance times a detour factor (1.3) at an
   unhurried walking pace (80 m a minute), with no routing API calls and no model calls (user
   decisions: no paid routing for cities we don't have, 2026-10-20; straight-line rather than LLM
   estimates, 2026-11-17). Held in memory for the plan, never stored as real `travel_times`.
4. **Plan** with the same retrieval, solver chain and checker.
5. **Save** what was gathered, so the next request for that city is fast. A city asked for often can
   later be promoted to curated by running the full offline pipeline for it.

### What it costs in guarantees

The spec promises that travel time between stops "is real, not estimated by a language model". That
promise holds for curated cities and **does not hold for on-demand ones**, and the plan must say so
rather than downgrade silently (the spec's rule for basic mode):

- The trip records that its travel times are estimates, and the response and UI say so, in the way
  basic mode is labeled.
- The checker treats estimated travel times as unverified, not as checked.
- Opening hours, budget and the rest of the solver's guarantees still apply, since they rest on
  gathered data, not on the estimates.

Why straight-line rather than LLM estimates (changed 2026-11-17, user decision): it is free,
gives the same answer every time, and can be tested, while an LLM estimate costs a call per set of
pairs and can be off by a wide margin for an unfamiliar street grid with no way to check it. It is
the same estimate Waypoint already uses when the routing service is down. It can be wrong where the
streets don't follow the straight line (rivers, highways, hills); that is why times are labeled as
estimates. A free OSRM graph per on-demand city would make them real, at the cost of build time.

### Other notes

- **Latency**: the first request for an uncovered city takes minutes, not seconds. It runs as a
  background job with progress events, which the job queue and SSE stream (Phase 7) already support.
- **Lookup cap** (user decision): Google Places lookups for an on-demand city are capped, both per
  build and per month, so an uncovered city can never run up an open-ended bill:
  `ON_DEMAND_MAX_PLACES_LOOKUPS` (per build, default 30) and `PLACES_MONTHLY_BUDGET_USD` (all builds).
  Narrow the candidates first and look up only the shortlist. At the cap, the build carries on
  without more lookups and the places it couldn't check are marked unverified; it never fails for it.
- **Currency**: see decision 9. It must land before on-demand cities ship, since those are the trips
  most likely to be abroad.
- **Schema**: `cities` needs to record whether a city is curated or on-demand, and `travel_times` (or
  the trip) needs to record that a time is estimated. The trip's `mode` stays `full`; the estimate is a
  separate flag, so the existing mode values keep their meaning.

## 9. Currency — the destination's prices, with the user's home equivalent

Decided 2026-10-20. Applies to every trip, curated or not.

- **Home currency** comes from the user's region, the way other sites infer it: the browser's
  language and region settings (`Accept-Language`, `Intl` in the page), and the country the request
  comes from, which the hosting edge reports from the IP address. Cookies don't carry location by
  themselves; the detected choice is *remembered* in a cookie, and the user can change it.
- **Trip currency** is the destination country's currency, derived from `cities.country` (ISO 4217
  via the standard Unicode CLDR territory data, so it works for any country).
- **Display**: every price is shown in the destination's currency, and when that differs from the
  home currency, with the current equivalent next to it: "€24 (≈ $26)". The same currency shows once.
- **Exchange rates**: a free daily reference-rate source, fetched once a day and cached, with the
  rate date shown next to converted amounts. Provider (verified 2026-11-16): ExchangeRate-API's
  keyless open endpoint (`open.er-api.com/v6/latest/USD`), 160 currencies, updated daily. Its terms
  allow caching and commercial use, **require the link "Rates By Exchange Rate API"
  (exchangerate-api.com) on pages that show converted amounts**, and forbid redistributing the data
  (so our API never serves raw rates), and call the rates informational, not for transactions.
  The free plan can end without notice: on failure, stored rates up to `FX_MAX_AGE_DAYS` old are
  used, then the budget is left out (fallback `currency`).
- **Budget**: the user states a budget in their home currency (or names another). The budget
  packager converts every price into the budget's currency with the cached rate before comparing.
- **Reproducibility**: the trip records the exchange-rate date it was planned with, as it records the
  data snapshot, so the checker and the eval compare against the same rates.
- **Schema**: money becomes an amount in minor units *plus* an ISO 4217 code, on prices and on trips
  (`budget`), because not every currency has cents (yen has none, some currencies have three
  decimal places). `trips` gains `home_currency` and the exchange-rate date. Today's `*_cents`
  columns become `*_minor` with a currency.

## 10. Multi-city and multi-country trips — trips as legs (PROPOSED; questions answered)

Proposed 2026-11-09. Waypoint should later plan a trip through several cities, across borders:
"four nights in Lisbon, then three in Porto", or "Paris, Amsterdam and Berlin in ten days". Nothing
here is built yet. This records the target shape, so work done before it lands doesn't block it,
and the user's answers to its open questions (at the end).

### The model: a trip is an ordered list of legs

| | Today | Proposed |
|---|---|---|
| Trip | One city, one date range | Ordered **legs**; a single-city trip is one leg, with no special case |
| Leg | — | A city (curated or on-demand), its start date and nights, its own hotel |
| Between legs | — | A **transfer** on the changeover day: from leg A's hotel to leg B's hotel |
| Shared across legs | — | Travelers, total budget (in the home currency, decision 9), day window, interests |
| Per leg | — | Places to include or avoid (resolved within that leg's city), optional extra interests |

### What changes, layer by layer

- **Parsing.** `TripConstraints` gains `legs: [{city, start_date, nights, must_include, must_avoid}]`.
  A request that names cities but not how to split the nights gets a clarifying question with a
  suggested split (answer 1). A named place is looked up in its own leg's city.
- **Retrieval.** Already city-scoped: each leg searches its own city. Walking times are already
  routed per city graph, and never between graphs (PR #28).
- **Solving.** Each leg goes through today's solver chain on its own: its hotel, its days, its
  opening hours, in its city's timezone. The changeover day loses the transfer's duration from its
  window: depart leg A's hotel in the morning, plan the rest of the day in leg B. Each leg has its
  own budget, set by the traveler or shared out by the planner (answer 3).
- **Transfers.** In v1 they are estimates, not bookings: a door-to-door duration and a price for
  the mode that fits the distance (ground for shorter hops, otherwise a flight), from free travel
  information (answer 2), shown as unverified estimates like on-demand walking times. The transfer
  price counts against the budget. Bookable rail and flight data is later.
- **Time.** Stop times stay local clock times, and each day belongs to a leg, so its timezone is
  its leg's city's. A transfer across timezones shows both local times.
- **Money.** Needs decision 9 first: each leg's prices are in its own country's currency, and the
  budget packager converts them into the budget's currency.
- **Degradation.** Each leg can degrade on its own (for example one leg on estimated walking
  times). The trip's mode is its worst leg's, and `fallbacks` record which leg fell back.
- **Schema.** A new `trip_legs` table (trip, sequence, city, start date, nights, hotel). `trip_days`
  gain their leg; `trips.city_id` becomes the first leg's city, or is dropped. `trip_constraints`
  splits into trip-level and leg-level fields.
- **Evaluation.** `TripRequest` gains legs; the checker checks each day against its leg's city and
  checks that transfers fit their days. The dataset needs multi-city cases.
- **API and UI.** `TripView` gains legs; the frontend (Phase 9) groups day tabs by leg and maps
  each leg.

### What already supports it

City-scoped retrieval, per-city timezone and public holidays, per-city routing graphs with
estimated times where no graph exists, place ids that carry their city, and the evaluation checker's
neutral plan format (dated days, named stops).

### Suggested order

After decision 9 (currency) and Phase 8b (on-demand cities), since a multi-country trip needs both:
1. legs in constraints and the schema, with today's trips as one leg;
2. per-leg solving with the budget shared out, and transfer estimates;
3. checker and evaluation cases for multi-city trips;
4. legs in the API and the frontend.

### Rules for code written before this lands

- Don't add new "one city per trip" assumptions: look a place's city up from the place, and keep
  timezone, holidays, routing and currency per city, never global.
- Keep pairs of places in different cities out of walking-time logic.
- When a design choice would block multi-city trips, flag it rather than assume a single city.

### The user's answers (2026-11-09)

1. **Splitting nights.** When the traveler names cities but not how long in each, **ask**, and put
   a suggested split in the question, weighted by each city's popularity within its country (from a
   web search for now, through the Phase 8 isolated extractor). Later, an internal list per country
   ranks its cities by popularity from research, and the suggestion comes from that instead.
2. **Transfers: ground and air,** with estimated door-to-door durations **and estimated prices**
   from current, free travel information. Google Flights has no public API and its terms forbid
   scraping, so the price source must be one with free, allowed access. **[VERIFY]** candidate
   sources (coverage, terms, rate limits) when transfers are built. Prices and durations are shown
   as unverified estimates; nothing is booked.
3. **Budget across legs: the traveler sets one per leg,** or leaves it to the planner. Left to the
   planner, it shares out the total (v1: by each leg's nights, carrying what one leg doesn't use into
   the next) and says how in the explanation.
4. **Limits: up to 5 legs and 21 nights** in total.
5. **Language: a separate decision** (a change to decision 2: a multilingual embedding model and
   other-language Wikivoyage), scheduled before the first non-English city. Multi-city work doesn't
   wait for it.

With these answered, decision 10 is ready to settle when its work is scheduled (after decision 9
and Phase 8b).

### Country and region trips: a broad plan first, then the full itinerary (proposed 2026-11-21)

The user wants to plan a trip to a country or region ("ten days in Japan, ¥400,000", "a week in
the Scottish Highlands") without naming the cities. Today that fails: the request names no city,
the geocoder finds a country, and Waypoint asks which city was meant. The proposal is two steps,
each with its own button and wait:

**1. The broad plan: where to go, quickly (about a minute, a few cents).**

- **Parsing** recognizes a country or region instead of a city, keeping the dates, nights,
  travelers, budget and interests as today.
- **Research leads, not the catalogue.** The step leans on web search for recommendations: travel
  guides, itinerary write-ups and Wikivoyage's own country and region pages ("Itineraries", "Cities",
  "Other destinations"). Pages go through the Phase 8 isolated extractor, never straight into a
  prompt, and the extractor returns facts: candidate cities, how long people stay, why they go, the
  source URL. No city has to be loaded for this step, which is why it's fast.
- **The model proposes a route** from those findings: an ordered list of legs within the limits
  (up to 5 legs, 21 nights), the nights in each, the transfer between each pair (mode, estimated
  duration and price, answer 2), and a rough budget per leg (answer 3). Each city carries its
  reasons and the sources behind them, so the traveler can see why it's there.
- **The traveler adjusts it** before anything expensive runs: drop or add a city, change nights,
  reorder. The broad plan is stored with the trip (its legs are the `trip_legs` above, with no days
  yet), so it can be reopened.
- **Honest labels:** the broad plan is research and estimates. It says so, and it makes no claims
  about opening hours or walking times, which only the full itinerary checks.

**2. "Build full itinerary": the existing planner, per leg.**

- For each leg, resolve its city (decision 8): reuse it if loaded, otherwise build it on demand.
  Builds run as background jobs, in parallel where the public services allow, with progress per
  city on the progress screen ("Kyoto: mapping the city…").
- Then plan each leg with today's pipeline on that leg's dates and budget share, and join the legs
  into one trip with the transfers on the changeover days (the layer-by-layer design above).
- A city whose build fails falls back to basic mode for that leg only; the rest of the trip is
  still fully planned, and the trip says which leg is basic.

**Keep what it learns (decision 11).** The research behind broad plans is saved per country: which
cities are recommended, for which interests, for how long, with sources and dates. This is the
"internal list per country" answer 1 anticipates. Later broad plans for the same country start from
it and only search for what's missing or stale, which makes them faster and cheaper.

**Costs and limits.**

- The broad plan: a search or two and a few cheap-model reads per trip, plus one primary-model call
  for the route.
- The full itinerary: today's cost per planned city (about $0.15–0.35) times the number of legs,
  plus build time of a few minutes for each city not yet loaded.
- Very large cities (Tokyo, London) can exceed the 15-minute on-demand build allowance on public
  OpenStreetMap servers. They need building in parts (central districts first), a self-hosted
  Overpass, or curating ahead of time (the curated-city shortlist).
- Countries whose place data is mostly not in English (Japan) wait on the language decision
  (answer 5) for good search quality, though the broad plan itself can work from English sources.

**Order.** This builds on multi-city legs, so it comes after step 2 of the suggested order above:
legs and per-leg solving first, then the broad-plan step and the "Build full itinerary" button, then
saving country research.

---

## 11. Research builds the catalogue — keep what trips learn (PROPOSED)

Raised by the user 2026-11-17: when a trip pays for research about a place, the result should
improve the catalogue for every later trip, not be used once and thrown away. As travelers use
Waypoint, they build out its database of places: later trips to the same city get faster, more
complete and cheaper.

### What is kept today, and what is wasted

| Research | Kept today | Wasted today |
|---|---|---|
| On-demand city build (8b): places, OSM hours, features, aspects, embeddings | Saved whole; the next trip reuses it | Nothing |
| Live checks (Phase 8): findings from venue sites, search results, Places | Every finding logged in `verifications` | Applied only as exceptions on that trip's dates; confirmed regular hours never become the place's hours |
| Evidence cache | In memory, 4 hours | Lost on restart; each worker process asks again |
| Hours looked up for places OSM has none for (8b.5) | Corroborated hours kept as the place's weekly hours (source 'verification', with the finding); a lookup with no result remembered for 30 days | Nothing |
| Wikivoyage text for on-demand cities (8b.3) | Saved as the place's description, with page URL and fetch date | Nothing |

### The proposal

1. **Learned hours become catalogue hours.** When findings meet the reconciler's corroboration
   bar (the venue's own site with high confidence, or two independent sources agreeing) and give a
   full weekly schedule, write it to the place's regular hours with its provenance: source
   (`verification`), the findings behind it, and the date it was confirmed. OSM rows are never
   overwritten: a learned schedule sits beside them under its own source, and the most trusted
   current one is used, as exceptions already are (manual > verification > osm).
2. **Closures become catalogue facts.** A corroborated permanent closure marks the place closed for
   every later trip (until a re-check says otherwise), instead of being rediscovered per trip.
3. **Store facts, not pages.** Keep the extracted, validated finding (status, hours, a quote of at
   most 200 characters, source URL), never page text: smaller, no copyright problem, and nothing an
   injected page can smuggle into a prompt later.
4. **Freshness.** Every learned fact carries a confirmed-on date and expires after a set time
   (config, e.g. 90 days for hours, longer for closures). A trip after that re-checks, refreshing
   the fact; a place that keeps checking out is cheap to confirm.
5. **Provider terms decide what may be kept.** Facts from the open web and OSM can be kept. Google
   Places content may only be cached for a limited time (`VERIFY_RETENTION_DAYS`, the purge job in
   SETUP-CHECKLIST), so it never becomes a permanent catalogue fact on its own; it can corroborate
   a web source. **[VERIFY]** Tavily's terms on storing results when this is built.
6. **Promotion.** A city asked for often, or with enough learned facts, is a candidate for the full
   offline pipeline (curated: OSRM graph, Wikivoyage dump), as decision 8 already suggests. Track
   requests per on-demand city to pick them.
7. **Measure it.** Report how often a trip was served from the catalogue without new lookups, and
   the lookup spend saved, so the benefit is visible as usage grows.

### Rules for code written before this lands

- Keep provenance on everything gathered (source, URL, date, confidence): it is what lets a fact be
  promoted later.
- Don't discard validated findings: `verifications` is the raw material for this decision.
- New research steps (8b.3, 8b.4) save their results under their own source, never only in memory.

---

## 12. Dev portal — cities, builds and costs, for the owner (PROPOSED)

Proposed 2026-11-21 (user). Nothing here is built yet. The owner wants an admin area inside Waypoint:
sign in, open a "Dev portal" tab, and from there see every city the database has, see which cities
travelers plan most, start batch builds of new cities, and see what the project is spending.

### Access: accounts, sign-in and an admin role

Waypoint has no accounts today: anyone who can reach the API can plan a trip. The portal needs them.

- **Accounts.** A `users` table (email, password hash, role, created and last-sign-in times) and a
  `sessions` table (a hash of the session token, the user, expiry). Passwords are stored only as a
  slow one-way hash (Argon2id); no plaintext password is ever written to code, the repository, logs
  or the database.
- **Sign-in.** `POST /auth/login` checks the password and sets the session in an HTTP-only,
  SameSite cookie (Secure once served over HTTPS); `POST /auth/logout` ends it. Failed sign-ins are
  rate-limited per email and per address.
- **The admin role.** The first admin is created by a command the owner runs on the machine:
  `python -m backend.admin create-user --email <email> --admin`. It asks for the password without
  showing it, so the password never passes through a chat, a file or shell history. The owner's
  email is entered there, not committed.
- **Enforced on the server.** Every `/admin/*` route checks the session and the role. The frontend
  shows a "Dev portal" tab only to admins, but hiding the tab is convenience, not security.
- **Before hosting** (it runs locally for now): HTTPS, CSRF protection on cookie-authenticated
  writes, and a second sign-in factor for admins.

### What the portal shows

1. **Cities, by country.** Every city in the database, grouped by country, curated and on-demand
   ("semi-curated") alike: its kind, snapshot date, number of places, share with opening hours,
   share with Wikivoyage descriptions, whether it has a walking graph, when it was built, and how
   many trips have been planned there. Actions: rebuild a city from fresh data, and promote an
   on-demand city to curated.
2. **Popularity leaderboard.** The most-planned cities, ranked by trips planned in the last 7 days,
   30 days and all time, with a chart. Beside it, the cities travelers asked for that Waypoint
   couldn't plan well (unsupported, failed builds, basic mode): the demand signal decision 11 uses
   to pick cities to promote.
3. **Build jobs.**
   - A searchable list of the world's cities: type a name, filter by country with toggles, select.
   - Up to **10 cities per job**. "Queue build" starts one job whose cities build **in parallel**.
   - Each city shows the same stages `scripts/add_city.sh` prints, live: download, places and opening
     hours, scores, descriptions, embeddings, walking graph, router. Then the same summary (places,
     share with hours, descriptions, embeddings).
   - A job history with each city's log, and the reason and a retry button when one fails.
   - Per job: curated (with a walking graph) or on-demand (faster, estimated walking times), and
     whether the model rewrites descriptions (it costs a little).
4. **Costs.**
   - Spend this week, this month and this year, by service and by purpose (trips, live checks,
     evaluation runs, builds).
   - **Live balances where a service exposes them:** OpenRouter's key endpoint gives usage and the
     remaining limit. Tavily: **[VERIFY]** whether its API reports usage or credits; if not, our own
     count of calls times its price, labeled as an estimate.
   - The CARTO map counter against its 980,000 monthly cap (`map_usage`).
   - The free services, listed so nothing paid is missed (Nominatim, Overpass, Geofabrik,
     Wikivoyage, ExchangeRate-API).
   - Optional alerts when a month's spend passes a set amount.
5. **Also worth having** (suggested):
   - **Health:** the database, the job queue, each region's walking router, the circuit breakers,
     whether Overpass answers.
   - **Recent trips:** request, city, mode, fallbacks, cost and time, to debug a bad plan.
   - **Evaluation runs,** with links to their `report.html`.
   - **Disk:** how much the downloaded extracts and walking graphs take.

### Data that changes

- **City definitions become data, not code.** Today a curated city needs an entry in
  `backend/pipeline/cities.py`, which needs a pull request. A `city_sources` table (name, country,
  timezone, the OSM boundary, the Geofabrik extract and URL, holiday subdivision, Wikivoyage article)
  replaces those entries, and the CLI and the portal both read it, so adding a city never needs a
  pull request. The boundary is stored as an **OSM relation id** found through Nominatim, not a name
  and admin level: matching by name is what failed for Charleston.
- **A city catalog to search.** GeoNames `cities1000` (every place over 1,000 people, CC BY 4.0;
  `cities15000` at first, widened on 2026-11-23 so small towns can be picked,
  credited in `CREDITS.md`) loaded into `city_catalog`: name, country, region, coordinates,
  population, Wikidata id. Geofabrik's region index maps a city's location to the smallest extract
  that holds it, so the download address is found, not typed.
- **Builds are recorded.** `build_jobs` (who, when, options, status), `build_job_cities` (each
  city's status, current stage, error, counts) and `build_events` (each stage as it happens, streamed
  to the portal the same way trip progress is).
- **One spend ledger.** Every paid call is recorded with its service, cost and purpose. Trips
  already record their model calls (`llm_calls`); evaluation runs and builds don't yet, and Tavily
  calls aren't counted at all.

### How builds run, and what they save

- **A builder worker** with its own job queue runs the `add_city` steps in Python (download, places
  and hours, scores, descriptions, embeddings are Python already), up to 10 cities at once.
- **The walking graph and router** need the OSRM image. A small OSRM builder service builds graphs
  and starts routers, behind an internal-only API; the builder worker asks it and never touches
  Docker (hosting is coming soon, see below).
- **Parallel, but polite and within the machine's limits.** Two cities in one Geofabrik region share
  one download and one graph. Walking-graph builds use a lot of memory, so only a couple run at once
  even when 10 cities are queued. On-demand builds keep to the public services' usage policies.
- **Saved as it goes.** Each city is written to the database when it finishes, in its own
  transaction, so one failure never undoes another city. No pull request is involved: city data is
  data. Note that the database and the downloaded files live on the machine running Waypoint (the
  `pgdata` Docker volume and `data/`), with no backup until it's hosted.

### Costs and limits

- A curated build costs mostly the optional description rewrite (New Orleans: $0.12; large cities a
  few times that). Downloads, loading, embeddings and graphs are free.
- Disk: an extract plus its walking graph (Louisiana: about 150 MB plus 730 MB).
- Very large regions (California, Japan) need Geofabrik's sub-extracts.

### Order

1. Accounts, the admin role, the create-admin command, sign-in, and the portal tab (empty shell).
2. Cities by country and the leaderboard: read-only, from tables that already exist.
3. Costs: OpenRouter's live balance, the CARTO counter, and the spend ledger extended to evaluation
   runs, builds and Tavily.
4. City definitions as data, the GeoNames catalog, and the Geofabrik region lookup.
5. Build jobs: the builder queue, the job tables, parallel builds, live progress, and the portal page.
6. Health, recent trips and evaluation runs.

### Hosting is coming soon (owner, 2026-11-21)

So the portal is built for a hosted Waypoint from the start, not adapted later:

- **No Docker access for the builder.** Walking graphs are built and routers started by a separate
  OSRM builder service that does only that, behind an internal-only API. The local-only shortcut
  (giving the builder the Docker socket) is dropped.
- **Sign-in hardened in part 1, not later:** HTTPS only (Secure cookies, HSTS), CSRF protection on
  every cookie-authenticated write, a second factor (authenticator app) for admins, and an audit log
  of admin actions (who built, rebuilt or promoted what, and when).
- **Storage that survives a server:** a hosted Postgres with backups instead of the local `pgdata`
  volume, and extracts and walking graphs on persistent storage (a volume or object storage), not a
  laptop folder. Builds write there.
- **Secrets** (API keys, the session signing key) come from the host's secret store, never from a
  committed file.
- **Public services at scale:** builds keep to Nominatim's and Overpass's policies, which suit a few
  builds, not many; a self-hosted Overpass (or curated builds from Geofabrik extracts only) is the
  path if portal builds become frequent.
- **Map tiles:** the launch provider decision (decision 7) is due before going public; CARTO's free
  tier and its 980,000 cap carry over until then.

### Open questions for the owner

1. ~~Does Waypoint stay on one machine, or is hosting planned soon?~~ Answered above: hosting soon.
2. ~~Portal builds: curated or on-demand by default?~~ **Curated by default, with a toggle per job
   to on-demand, and the projected difference shown before the job is queued** (owner,
   2026-11-21). For the selected cities, side by side:
   - **Money:** on-demand builds call no model, so $0. Curated builds are $0 too unless rewritten
     descriptions are on; then the estimate is each city's number of Wikivoyage listings (read from
     the dump before the job starts) times the measured cost per listing (New Orleans: $0.12 in
     all). Shown per city and in total, against this month's spend so far.
   - **Time:** curated is slower (a full regional download plus a walking-graph build, minutes to
     tens of minutes for a large region); on-demand is a few minutes per city on public servers.
     Estimates come from past builds' recorded durations, by extract size.
   - **Disk:** curated keeps the region's extract and walking graph (Louisiana: about 150 MB plus
     730 MB; shared by every city in that region); on-demand keeps only the database rows.
   - **What you get:** real walking times and a fixed snapshot (curated), against straight-line
     estimates (on-demand).
   Once hosted, storage and build time have a price of their own; the projection adds them from the
   host's rates when those are known.
3. ~~Rewritten descriptions: on or off by default?~~ **Off by default** (owner, 2026-11-21): portal builds
   keep Wikivoyage text as written, which is free; turning the rewrite on for a job shows its
   projected cost first (above).
4. ~~Will anyone besides the owner get admin access?~~ **Others later** (owner, 2026-11-21). So:
   - admins are a role on accounts, not one hard-wired owner: an admin can invite another admin
     (an emailed, single-use, expiring invite link; the invitee sets their own password and second
     factor), and remove one, but never the last admin;
   - the audit log names which admin did each action;
   - a narrower role (for example read-only: cities, leaderboard and costs, but no builds) can be
     added when a second person needs it, without changing the design.

With all four answered, decision 12 is ready to build in the order above.

---

## 13. Building multi-city trips, and a backend review (BUILT, MOSTLY)

Proposed 2026-11-23, after the trip card (option A) made several cities per trip the front door,
and built in PR #69, one job per leg included (except transfer sources v2, region-level research
and multi-city evaluation cases: see the plan's "Not built yet"). The full plan is
`docs/multi-city-plan.md`; this is its summary.

- **Unchanged behaviour first.** A single-city trip is one leg through the same code path. The 30
  evaluation cases are replayed through the new checker on every PR and must keep their verdicts,
  and `TripView` stays backward compatible for a release.
- **One job per leg.** `plan_trip` parses, resolves the cities, estimates transfers and shares out
  the budget, then defers a `plan_leg` job per leg; the last to finish defers `finish_trip`, which
  joins them, rebalances the budget once, and explains the whole trip. Legs run in parallel, at most
  2 per trip, below new trips in priority.
- **The solver gains per-date day windows** for changeover days; transfers come from a distance
  model first, then open sources checked under decision 10's [VERIFY], cached in
  `transfer_estimates`.
- **Spend:** a per-leg cap ($0.60) plus the trip's own calls ($0.30), instead of one $1 cap.
- **Suggesting cities (added 2026-11-23 at the owner's request).** "Tokyo and Osaka, plus two or
  three more": the trip stops at a `suggest` step and offers cities with reasons, suggested nights
  and how to get there. They're scored from city-level facts only (the catalogue, notability,
  Wikivoyage's country lists and lead paragraphs, interest fit, route fit), with one cheap call for
  the wording. No suggested city is built until the traveler accepts it. The research is kept per
  country, and it is most of decision 10's broad plan.
- **Backend review:** the agent loop is the largest cost and mostly follows a fixed recipe; every
  reasoning stage uses the primary model; evidence is cached only in memory; walking is the only
  way around; plans are over-packed; visit lengths and prices are mostly guesses; evaluation covers
  one city. Each has a recommendation, and the AI/ML ideas are ranked by value for effort.
- **Order:** the cost quick wins first, since every saving is multiplied by the number of legs, then
  multi-city in ten short PRs, then plan quality.

### Pace, nights out and getting around (owner, 2026-12-02; PR #73)

- At most breakfast, lunch and dinner a day. Bars only from 17:30 and only on nights out, which
  the planner asks about (how many, until when) when nightlife is an interest. A pace (relaxed 5
  stops a day, balanced 8, packed 11) read from the card or the description, and times kept free.
- **Rides:** a walk over 15 minutes gets a taxi estimate, and becomes a ride, with its fare held
  back from the budget, when the traveler is willing to pay.
- **Public transport, first version.** Transitous (the public MOTIS instance) was considered and
  rejected: its usage policy forbids commercial use and expects open-source code and light traffic.
  Instead Waypoint runs MOTIS itself (`docker/transit`): when a trip first plans in a city, the
  service picks that city's open GTFS feeds from the Mobility Database catalogue, imports them, and
  serves routes. One MOTIS process per city, no street map (walks to and from stops are estimated
  from distance), feeds refreshed weekly when asked for. Cities without open feeds keep the taxi
  estimate.
- **To revisit before launch (stronger infrastructure):** one MOTIS instance over whole regions
  with OpenStreetMap street routing (real walking legs, better stop choice), scheduled feed
  refreshes instead of on-request ones, GTFS-realtime delays, feeds that need API keys, fares from
  GTFS Fares v2 instead of one typical fare per boarding, and capacity planning (memory per region,
  more than one machine). Each feed's licence is recorded with the network and must be checked
  for commercial use and attribution before launch [VERIFY].

---

## Consolidated deltas to the spec

Apply these when writing Phase 1 and Phase 2 code:

Status: 1, 2, 3 and 7 are applied in migration `0002_data_model` (2026-10-15). The rest land with the
ingest, aspects, Wikivoyage and retrieval code.

1. `places.embedding` → `vector(768)`
2. `place_aspects`: drop `review_count`, add `source` + `sample_size`, drop the `cleanliness` aspect
3. New `osm_features` table (geometry + kind + GiST index) written by `ingest_osm.py`
4. `pipeline/aspects.py` becomes SQL over PostGIS, not an LLM batch job
5. No Yelp anywhere — remove it from the stack table, the data downloads, and the attribution list
6. `pipeline/ingest_wikivoyage.py` gains a Haiku description-cleanup pass through the Batch API
7. Add the `trip_events` table (see `SETUP-CHECKLIST.md` §5) — needed for `Last-Event-ID` SSE resume
8. bge query/document prefix asymmetry handled in `retrieval/queries.py`
9. LLM calls go through OpenRouter (`OPENROUTER_API_KEY`, `LLM_BASE_URL`) using the Chat Completions
   format — the spec's "Anthropic or OpenAI API" row becomes OpenRouter
10. Uncovered cities get an on-demand build (decision 8): a new Phase 8b, a step on the degradation
    ladder before basic mode, estimated travel times labeled as such, and capped paid lookups
11. Money carries a currency (decision 9): `*_cents` columns become minor units plus an ISO 4217
    code, trips record home currency and exchange-rate date, and prices display in the destination's
    currency with the home-currency equivalent
