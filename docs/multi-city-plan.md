# Multi-city trips: the build plan, and a review of the backend

Decision 13, proposed and built 2026-11-23 (PR #68), apart from what "Not built yet" lists.

## What PR #68 built, and what it didn't

**Built:**
- Legs, transfers, suggested cities, country research, transfer estimates and a shared evidence
  cache in the database (migration 0023, with every old trip backfilled as one leg).
- Parse prompt v5 (legs, open slots, "N days" is N−1 nights, plus a rule that enforces it), the
  trip card's fields settling the basics, and chosen suggestions added in the shortest order.
- Per-date day windows in both solvers; the arrival day starts an hour after the transfer lands.
- `backend/harness/legs.py`: suggest and stop, resolve every city, estimate transfers, share the
  budget (transfers first, then by nights, fixed up front), plan each leg through the one-city
  steps, join, and one explanation (prompt `explain_trip`). A leg that fails gets a basic plan for
  its own days only.
- **One job per leg (A5):** the trip's job prepares the legs and queues a `plan_leg` job for each,
  so the cities plan at the same time, each on its own worker with its own time limit, $0.60 cap
  and verification round. A city not loaded yet is built by its own leg's job, so builds run at
  once too. The last leg to finish queues `finish_trip`, which explains the trip and marks it done.
  A leg whose job fails is recorded as failed and the trip still finishes. Five trip workers
  (`TRIP_WORKERS`), one per city of the largest trip. Tests, the command line and evaluation plan
  the legs one after another in a single job, through the same functions.
- A one-city trip keeps its $1 cap, its time limit and its single job unchanged.
- City suggestions from Wikivoyage's country lists, Wikidata and the catalogue, with one cheap
  call for the wording; the public catalogue endpoints; the trip card, the suggestions panel, leg
  tabs and transfer cards in the frontend.
- Quick wins: stuck trips are recovered when read, evidence is shared through Postgres, and the
  "N days" rule.

**Checked live:** New Orleans then Baton Rouge, two nights each: planned in 135 s for $0.36, a bus
estimate of 3 h 15 that moved Baton Rouge's first day to 14:26, each city with its own hotel and
live checks. "Tokyo plus two more": Kyoto, Osaka and Kanazawa suggested in 47 s for $0.03, with
nothing built.

**Not built yet:**
- Budget savings don't carry from one city to the next: the legs plan at once, so shares are
  fixed by nights up front (prices are mostly unknown, so carrying rarely applied anyway).
- A city that's ambiguous or can't be found, when it isn't loaded, is found out in its own leg's
  job, which gives it a basic plan instead of asking which one was meant.
- Up to five unseen cities can build at once against the public map servers, more than the
  two the plan suggested for politeness.
- Transfer sources v2 (A8): estimates are the distance model only. Ferries are never chosen.
- Region-level research: suggestions read only the country's Wikivoyage article, so "Louisiana
  plus two more" gets cities from the whole country.
- Multi-city evaluation cases and checker changes (A13), and the 30-case replay gate.
- Model routing by stage (B2, findings 1 and 2) needs a paid evaluation run first.

Decision 10 settled *what* a multi-city trip is: an ordered list of legs, up to 5 legs and 21
nights, with estimated ground and air transfers, a budget per leg or shared out by the planner, and
a clarifying question with a suggested split when the nights per city aren't given. This document
is the *how*: what changes in each layer, how the AI stages change, how operations change, and how
today's single-city trips keep working exactly as they do now. Part B reviews the whole backend and
lists where AI and machine learning can improve it. Part C puts it all in order.

The trip card (option A, on the "Starting a Trip" plan page) is the front door: travelers pick a
country and tick several cities. That makes multi-city trips the next thing to build.

---

## Part A — Multi-city trips

### A1. What must not change

These hold after every PR in this plan. Each one is checked by a test or an evaluation run, not by
reading the code.

1. **A single-city request plans exactly as today.** It becomes a trip with one leg, through the
   same code path, with no special case. Same stages, same events, same fallbacks, same cost.
2. **The 30 evaluation cases keep their verdicts.** Before the first PR, record replay outputs for
   every case (a paid run, capped, asked first). Every later PR replays them through the new checker
   for free in CI and must give identical verdicts.
3. **The API stays backward compatible.** `TripView` keeps `city`, `constraints` and a flat `days`
   list for one release; legs and transfers are added beside them.
4. **The degradation ladder keeps every rung**, and gains per-leg rungs. A solved plan is still
   never swapped for a basic one.
5. **Spend stays capped.** A trip still can't spend past its cap, and the monthly budget still
   stops new trips.
6. **The security rules hold:** web pages only reach the isolated extractor, and evidence only
   touches places in that leg's candidate set.

### A2. How a multi-city trip runs

```
parse ─▶ [open slots?] suggest cities, traveler picks ─▶ (no city is built before this)
            (A15: city-level research only, seconds)

      ─▶ resolve every leg's city ─▶ estimate transfers ─▶ share out budget and time
            (built on demand,           (between each pair)      (per leg)
             in parallel)
      ─▶ plan each leg  ─────────────────────────────────▶ join ─▶ explain the whole trip
         (today's pipeline: retrieve, verify, solve,        (one plan,
          on that leg's dates, window and budget)            transfers on changeover days)
```

A single-city trip goes through the same steps: one leg, no open slots, no transfers, the whole
budget to its one leg.

### A3. Data model

New tables and columns. Migration with backfill: every existing trip gets one leg from its
`city_id`, dates and hotel, so old trips read the same through the new views.

| Table | Fields | Notes |
|---|---|---|
| `trip_legs` (new) | trip, sequence, city, start_date, nights, budget share (minor units and currency), hotel, mode, walking_times, fallbacks | One row per city. A single-city trip has one. |
| `trip_transfers` (new) | trip, from leg, to leg, date, mode (rail, bus, car, ferry, flight), depart and arrive (local times, each in its own city's timezone), duration, distance, price estimate and currency, source, `estimated` (always true in v1) | One per changeover. Nothing is booked. |
| `trip_days` | gains `leg_id` | A day belongs to one leg, so its timezone is its leg's city's. |
| `trip_constraints` | splits into trip-level (travelers, total budget, interests, day window) and `trip_leg_constraints` (must include and avoid, extra interests, budget share given by the traveler) | Named places resolve within their own leg's city. |
| `trips.city_id` | kept, set to the first leg's city | Read by the portal and the leaderboard today. Dropped once nothing reads it. |
| `transfer_estimates` (new) | origin city, destination city, mode, duration, price, source, confirmed date, expiry | The research cache for city pairs (decision 11): the second Lisbon to Porto trip doesn't look it up again. |

### A4. Constraints and parsing (the AI's first stage)

- **`TripConstraints` becomes trip-level fields plus `legs`.** Each leg has a city (with region and
  country, as parse v4 already gives), start date, nights, must include, must avoid. Validation: 1
  to 5 legs, at most 21 nights, legs back to back, nights adding up to the trip's.
- **Parse prompt v5** produces legs. When the traveler names several cities but no split, it asks,
  and the question carries a suggested split (decision 10, answer 1). Until the popularity list
  exists, the split follows each city's notability (Wikipedia language count, the same signal the
  trip card ranks cities by), weighted by the traveler's interests.
- **Structured input from the trip card skips most of parsing.** The card sends the cities with
  their catalogue ids and nights, the dates, travelers and budget. The parse stage takes those as
  given and only reads the free text for interests, places to include or avoid, and limits. That
  removes the clarifying questions for the basics, and the parse call gets smaller and could run on
  the cheap model (B2, finding 2).
- **Open slots.** A traveler may know some cities but not all: "Tokyo and Osaka, plus two or three
  more, 10 nights". Parse v5 gives the fixed legs plus `open_slots: {min: 2, max: 3}` and the
  nights left for them. The trip card has the same thing as a control ("Suggest more cities: 2–3").
  Open slots lead to the suggestion step (A15), never to a city build.
- **Free-text requests still work.** "Four nights in Lisbon then three in Porto" goes through parse
  v5 as now. Answers to clarifying questions keep being added to the request, as #63 built.
- **Prompt change process:** v5 is added beside v4, both run over the 30 cases plus the new
  multi-city cases (one capped paid run, asked first), and v5 only replaces v4 when the 30 verdicts
  match.

### A5. Running the legs: one job per leg

Today one Procrastinate job plans the whole trip, inside a 300-second timeout, on a worker running
one trip at a time (OR-Tools holds Python's lock while it solves, so threads don't help). Five legs
in one job would blow the timeout, and one slow leg would fail them all.

**Recommendation: fan the legs out.**

1. The `plan_trip` job parses, resolves the cities, estimates transfers, shares out the budget, and
   writes the legs. Then it defers one `plan_leg` job per leg on the trips queue and ends.
2. Each `plan_leg` job runs today's pipeline for its leg, with today's time budget and timeout, and
   saves its days. A leg that fails is marked on its own (A9); the others carry on.
3. The last leg to finish (a counter on the trip, updated under a row lock) defers `finish_trip`,
   which joins the legs, puts the transfers on the changeover days, rebalances the budget once if a
   leg was short (A7), writes one explanation for the whole trip, and marks the trip done.

**What this changes in operations:**

- **Legs plan in parallel**, so a 3-leg trip takes about as long as its slowest leg when workers
  are free. Each worker still runs one job at a time.
- **Fairness:** a 5-leg trip must not make a single-city traveler wait. Leg jobs get a lower
  priority than new trips' first jobs, and one trip runs at most 2 legs at once.
- **Workers:** 2 replicas today. Multi-city trips need 3 or 4 to keep waits short; each worker
  holds the embedding model, about 1 GB. The portal's Health section shows the queue's waiting time,
  so the need is visible.
- **City builds:** a trip with several unseen cities builds them as background jobs on the builds
  queue, at most 2 at once, out of politeness to the public map servers. Each leg waits for its own
  city, and the progress screen shows each one ("Kyoto: mapping the city…").
- **Stuck legs:** recovery like part 6's for builds. A leg whose job no live worker holds is marked
  failed after 2 minutes, and that leg falls back to basic.

### A6. Changeover days

- The solver today has one day window for the whole trip (09:00–22:00 by default). It gains a
  window **per date**, so a changeover day can be shorter. No behaviour changes until a window
  differs.
- **Leg A's last day** ends when the traveler leaves for the station or airport: departure time
  minus the trip to it (estimated from the hotel). **Leg B's first day** starts at arrival plus the
  trip to the hotel plus 30 minutes to check in.
- The default departure is mid-morning (10:00) for ground and early afternoon for flights, so the
  changeover day isn't wasted, and it fits the day's opening hours. The traveler can change it later
  in the result.
- Each leg chooses its own hotel, through today's stay-area optimizer.

### A7. Money across legs

- **The traveler's own split wins** (decision 10, answer 3). Left to the planner: subtract the
  transfer estimates from the total, then share the rest by nights times each city's price level
  (Tokyo's night costs more than Hanoi's), not by nights alone.
- Decision 10 said "carry what one leg doesn't use into the next". With legs planned in parallel
  that can't happen during planning, so it happens in `finish_trip`. When one leg's budget was the
  binding constraint and another left money unused, re-solve the short leg once with the leftover.
  One round at most, so time stays bounded.
- Each leg's prices are in its own currency, converted with the day's rates (decision 9), as today.
- **Known gap that matters more now:** OSM rarely has prices, so today the budget really only
  covers the hotel (B2, finding 8). A per-leg budget split rests on price estimates being better.

### A8. Transfers

A new module, `backend/transfers/`: pure functions plus a small repository, so it is testable
without the network.

1. **v1, a distance model, no network:** great-circle distance chooses the mode (under 300 km
   ground; 300–800 km rail where both cities have a station, else a flight; over 800 km a flight;
   water in between means a ferry or a flight). Duration is getting to the station or airport, plus
   distance over the mode's typical speed, plus getting from it. Price is distance times a per-km
   rate for the mode, scaled by the country's price level. Always labeled an estimate, like on-demand
   walking times.
2. **v2, open sources, checked first:** Transitous (the community MOTIS router) for European and
   other public transport timetables, an OSRM car profile for driving, and web research through the
   isolated extractor for prices ("train Lisbon to Porto price"). The extractor gets a
   `TransferFinding` schema in the same enum-shaped style: mode, duration, price range, operator,
   quote, source. **[VERIFY]** each source's coverage, terms and rate limits before use, as
   decision 10 requires. Google Flights and scraping stay out.
3. **Kept, not thrown away:** every estimate and finding goes into `transfer_estimates` with its
   source and expiry (decision 11).
4. The transfer's price counts against the trip budget, and its time against both changeover days.

### A9. Degradation, per leg

- Each leg has its own mode, walking times and fallbacks. **The trip's mode is its worst leg's.**
- New rungs: `transfer` (no estimate could be made, so the changeover day keeps its full window and
  the explanation says so), and `leg_basic` (one leg couldn't be planned, so it gets a basic
  itinerary for its days only, under the basic notice for that leg; the rest of the trip stays
  fully planned).
- A leg whose city build fails gets `leg_basic`; it never stops the trip.
- `eval/fallback_rate.py` counts rungs per leg as well as per trip.

### A10. Verification and spend

- **Live checks:** the 20-stop cap becomes 20 per leg and 60 per trip, with the per-trip time
  budget split the same way.
- **Model spend per leg today:** the agent loop is about $0.13 and extraction about $0.11 (Tokyo).
  A 5-leg trip at today's rates would be about $1.20, over `LLM_TRIP_BUDGET_USD` ($1). The cap
  becomes **per leg ($0.60) plus the trip's own calls ($0.30)**, still checked before every call.
  Part B's cost findings (agent loop, model routing, persistent evidence cache) should land first,
  because every saving is multiplied by the number of legs.
- Tavily credits scale with legs too: 67 of 1,500 used this month. At about 20 lookups per leg,
  monthly capacity is the binding limit before money is. The portal's Costs section already shows it.

### A11. Explanation (the AI's last stage)

- One explanation for the whole trip, from per-leg facts plus the transfers, written by the primary
  model. The facts are the same per leg as today (`why_these_places`, live checks, relaxations,
  walking-times label), plus the budget split and how it was decided.
- The explain prompt gains a short multi-city section: name each leg, the transfer days, the
  budget split. Its template fallback writes one paragraph per leg.

### A12. API and frontend

- **`TripView`** gains `legs` (city, dates, hotel, days, mode, walking times, fallbacks) and
  `transfers`. `city` stays as the first leg's, and `days` as all days flattened, for one release.
- **Progress events** gain an optional leg: "Porto: checking opening hours". The planning page
  groups stages by leg, under the trip-level stages.
- **The result screen** shows a tab per leg, each with its own map and days, and a transfer card
  between legs (mode, times in each city's own time, duration and estimated price, labeled
  estimated).
- **The trip card** sends the legs directly (the "Starting a Trip" plan's build parts 2 to 4).

### A13. Evaluation

- `TripRequest` gains legs. The checker checks each day against its leg's city, timezone and opening
  hours, checks that each transfer fits its changeover day, and counts transfer prices in the budget.
- **New cases:** multi-city cases between loaded cities (New Orleans and Baton Rouge, 130 km by
  road) and on-demand pairs (Lisbon and Porto, Kyoto and Osaka), including:
  - a split the traveler didn't give (expects the question)
  - a cross-border pair (two currencies)
  - a pair that needs a flight
  - a leg whose city can't be built (expects `leg_basic`)
- **Regression gate:** the 30 existing cases replayed through the new checker in CI, free, on every
  PR (A1, rule 2).

### A14. Build order

Short PRs against main, each shippable, none stacked. Steps 1 to 3 change no behaviour.

1. **Legs inside, one leg each.** `trip_legs` and `trip_days.leg_id` with backfill; constraints
   carry legs; the orchestrator plans "each leg" through a loop of one. The tests and the 30-case
   replay show no change.
2. **Per-date day windows** in the solver models and both solvers. No change until a window differs.
3. **Transfer estimator v1** (distance model) and `transfer_estimates`, pure and tested.
4. **Several legs in one job**, behind `MULTI_CITY_ENABLED` (off by default): budget sharing,
   changeover windows, transfers, the join, the per-leg cap, per-leg degradation. Sequential first,
   so it's simple to check.
5. **Fan-out:** `plan_leg` and `finish_trip` jobs, priorities, at most 2 legs at once, stuck-leg
   recovery.
6. **Parse v5:** legs and the nights-split question. One capped paid evaluation run on the 30 cases
   plus the new multi-city ones, asked first.
7. **Suggesting cities (A15)**, in two PRs:
   - the country research cache and the scoring, no model and no screens, tested against the
     suggestion evaluation cases
   - the `suggest` outcome, answers with choices, and the suggestion cards on the planning page and
     the trip card
8. **API and screens:** legs and transfers in `TripView`, progress by leg, result tabs by leg,
   transfer cards.
9. **The trip card** (places search API, the card, structured requests).
10. **Checker and multi-city evaluation cases**, then the flag turns on by default.
11. **Later:** transfer sources v2, then decision 10's country and region "broad plan" step. It is
    the suggestion step with every slot open, so A15 builds most of it.

### A15. Suggesting cities the traveler hasn't picked

"I want Tokyo and Osaka, and two or three more, I don't know which." Waypoint should suggest the
others, explain why, and let the traveler choose, **without building any suggested city**. A city
is only built once it's accepted into the plan. Building a city takes minutes and planning one costs
cents; suggesting five should take seconds and cost about a cent.

**What a suggestion is built from: city-level facts only, never place data.**

| Signal | Source | Cost |
|---|---|---|
| Which cities exist, where, how big | The catalogue (GeoNames cities1000, already loaded: 172,063 places) | Free, local |
| How well known each is | Wikidata sitelink count (the notability column, B3) | One fetch per country, kept |
| Whether travelers go there, and why | Wikivoyage: the country and region pages' "Cities" and "Other destinations" lists, and each candidate city's lead paragraph and "Understand" section | A few API calls per country, kept |
| How well it fits the traveler | The lead paragraph embedded with the local model (bge-base, as places are), compared with the traveler's interests | Free, local |
| How it fits the route | Distance and the transfer estimate (A8, distance model) from the fixed cities | Free, local |
| What we already know | Whether it's loaded, and whether past trips went there | Free, local |

The country facts go in a **`country_research`** table: country, catalogue city, Wikivoyage title,
how Wikivoyage lists it (city, other destination, in an itinerary), lead paragraph, its embedding,
sources, fetched date, expiry. This is decision 10's "internal list per country". The first Japan
request fetches it (about 10 to 20 seconds); later ones read it.

**Scoring, deterministic and explainable:**

```
score = notability × interest fit × route fit × listed-by-Wikivoyage bonus
route fit = how little the city adds to the trip's travel, given the fixed cities and the nights
```

- Only places in the catalogue and in the right country can be suggested, so a made-up city is
  impossible by construction.
- The route rule prefers cities near the fixed ones or between them: Kyoto and Nara sit between
  Tokyo and Osaka; Sapporo is a flight away. A far city can still be suggested when it scores high
  on interests, with its travel cost shown.
- Diversity: at most one suggestion within about 40 km of another, so the list isn't five Osaka
  suburbs.
- Day trips: a city within about an hour of a fixed one is offered as a day trip from it, as well
  as a leg of its own (Nara from Osaka). A day trip is planned inside the existing leg once accepted,
  so it needs no new hotel.

**One cheap model call writes the reasons.** It gets the top 8 candidates with their facts (lead
paragraph, distance, transfer estimate, matched interests) and returns, per city, one or two
sentences and suggested nights, as structured output. It may only reorder or drop the candidates it
was given; a name not on the list is discarded. Without the call (it failed, or the trip's cap),
the cards show the facts without the prose. Cost: about $0.003–0.01.

**The feedback step: a new outcome, `suggest`**, beside `clarify`, using the answer flow #63
built:

1. The trip stops at the suggestion step, with an event carrying the cards.
2. The planning page shows them: "You have 4 nights left for 2–3 more cities." Each card shows:
   - the city, with why it fits ("Kyoto: temples and gardens, matches *temples*")
   - suggested nights, and how you'd get there ("2 h 15 by train from Tokyo, estimated")
   - "Already loaded" or "Needs mapping, about 5 minutes"
   - its sources
3. The traveler taps cards to add them, as with the trip card's city tags. They can also search for
   any other city, or choose "Let Waypoint choose" (take the top suggestions).
4. The answer goes to `POST /trips/{id}/answer` with **choices** (catalogue ids and nights) as well
   as optional text, so it's structured, not reparsed.
5. The order of the legs is chosen to keep travel short (the cities are few, so every order can be
   tried) and shown before planning, so the traveler can change it.
6. Only now are the accepted cities built and planned (A5). The cities not chosen stay in
   `trip_suggestions` with their scores, for evaluation and for learning which suggestions people
   keep.

**On the trip card,** the same cards appear before planning even starts: the traveler picks Japan,
ticks Tokyo and Osaka, sets "Suggest 2–3 more", and the suggestions load into the card as extra
city tags marked "suggested". Ticking one makes it part of the trip, as the + tag does.

**Data model additions:**
- `country_research` (above)
- `trip_suggestions`: trip, round, catalogue city, score parts, reasons, suggested nights, whether
  accepted
- `trips.open_slots`: min, max, nights

**Evaluation:**
- Suggestion cases with sensible answers. Japan, from Tokyo and Osaka with "temples, food": Kyoto,
  Nara, Hiroshima, Kanazawa or Hakone should make the top 5. Portugal, from Lisbon with "beaches":
  Lagos or Faro.
- Measured by hits in the top 5, by the route detour added, and by "no city outside the catalogue",
  which holds by construction.
- Most of it is free: the scoring needs no model, so it runs in CI on a recorded copy of the
  country research.

**What it changes elsewhere:**
- **Parsing:** `open_slots`, and "a few more cities" read as 2–3 (A4).
- **Orchestration:** a stop before the legs are planned, like a clarifying question. No city is
  resolved or built until the answer comes.
- **Spend:** one cheap call plus Wikivoyage fetches the first time per country. Nothing per
  suggested city.
- **Decision 10's broad plan:** it's this step with every slot open ("ten days in Japan"), plus
  research beyond Wikivoyage. So A15 builds most of it.

---

## Part B — Backend review

### B1. What is working and should stay

- **The stage contract and the degradation ladder.** Every failure has a named rung, a recorded
  fallback and an honest label. This is what makes multi-city per-leg degradation cheap to add.
- **The solvers are deterministic and checkable:** budget first (exact knapsack), then routing with
  real time windows, then a greedy fallback. Multi-city reuses them unchanged apart from per-date
  windows.
- **The security model of the verification layer:** isolated extractor, enum-shaped findings,
  quotes checked against the page, bounded blast radius, corroboration. New research (transfers,
  country plans) should reuse it, not bypass it.
- **Provenance everywhere** (decision 11), so learned facts can be promoted and audited.
- **One datastore.** Postgres does places, vectors, geography, jobs, events and spend, so
  operations stay simple.
- **An evaluation harness with arms**, a replay arm, a checker and fallback rates: the right base
  for gating AI changes.

### B2. Findings, most valuable first

Numbers are from the development database's `llm_calls` and the Tokyo trip of 2026-11-22 (101 s,
$0.29, cap $0.50).

| # | Finding | Evidence | Recommendation |
|---|---|---|---|
| 1 | **The agent loop is the biggest cost and mostly follows a fixed recipe.** | Agent calls: $0.204 over 8 calls, the largest line item. Its prompt lists the steps (search per interest, food, lodging, solve). A deterministic retrieval of the same shape already exists as the fallback. | Add an evaluation arm that plans with the deterministic retrieval and no agent. If it matches on the 30 cases, make it the default and keep the agent for requests it can't handle (several named places, unusual interests), or run the agent on the cheap model. Expected saving: about 45% of a trip's cost and 10–15 s. This matters most before multi-city multiplies it. |
| 2 | **Every reasoning stage uses the primary model.** | Parse ($0.012 and 5.8 s each), the agent and the explanation all call the primary model; only extraction and basic mode use the cheap one. | Route by stage, decided by evaluation, not by guess: parse on the cheap model with the existing validation and retry (and mostly skipped once the trip card sends fields); explanation stays on the primary model, where tone matters. |
| 3 | **Verification evidence is cached in memory only.** | `EvidenceCache`: 4 hours, per worker process, lost on restart. Tokyo made 46 extraction calls for 20 checked stops. | Move the cache to Postgres, keyed by place, provider and date (decision 11, step 4), so both workers and later trips share it. Fewer extraction calls and Tavily credits on popular cities. |
| 4 | **Walking is the only way to get around.** | One Tokyo day planned 300 minutes of walking. | Short term: a daily walking cap in the solver (a dimension limit, like meal slots) and a "transit or taxi" estimate for long hops, labeled. Long term: a public transport router per region (MOTIS or OpenTripPlanner from GTFS feeds) beside OSRM. Big cities need this before they plan well. |
| 5 | **Plans are over-packed.** | HANDOFF noted it on the first evaluation; the router maximizes visits. | A pace setting (relaxed, normal, packed) on the trip card, mapped to a cap on stops per day and a free break in the afternoon. Measured by an evaluation metric: stops per day and idle minutes. |
| 6 | **Visit lengths are one number per category.** | `VISIT_MINUTES`: every attraction 60–120 min, every restaurant 45–90. | Estimate each place's visit at build time (B3) and store it. A cathedral and a national museum aren't the same hour. |
| 7 | **Prices are mostly unknown, so the budget covers the hotel only.** | The explanation says it on most trips. | Price estimates (B3): Wikivoyage listings carry price text, OSM has tags (stars, cuisine, brand), and countries differ in price level. Stored as estimated price bands, labeled. Needed for per-leg budgets (A7). |
| 8 | **Ranking is similarity only.** | Interest value is each place's similarity to the queries, rescaled. Famous and obscure places score alike if their descriptions match equally. | Add a notability prior (Wikidata sitelink count, Wikivoyage presence), blended with similarity. The same signal ranks the trip card's cities. |
| 9 | **Evaluation covers one city.** | All 30 cases are New Orleans; on-demand and non-US cities are tested only by hand. | Add cases for Charleston, Providence, Ljubljana, Kuala Lumpur and Tokyo (loaded already), then the multi-city cases (A13). Add an LLM-as-judge score for what the checker can't see (pacing, variety, fit to interests), calibrated on a few hand-scored plans. |
| 10 | **Parsing is inconsistent on trip length.** | "6 days" was read as 6 nights once and 5 nights in other runs. | A rule after parsing ("N days" means N−1 nights unless "nights" is said), plus evaluation cases. The trip card removes the ambiguity. |
| 11 | **A trip whose worker died stays running.** | Two trips sat queued; part 6 now flags them as stuck, but nothing recovers them. | The same recovery as builds: a trip whose job no live worker holds is marked failed with a reason, and the traveler can retry it. |
| 12 | **Circuit breakers aren't visible.** | They live in each worker's memory; the Health section says so. | Workers write breaker state to a small table every few seconds, and Health reads it. |
| 13 | **Stage timings aren't summarized.** | Events have timestamps, but nothing reports p50 and p95 per stage. | A portal panel computed from `trip_events`: time per stage, and how it changes after each PR. |
| 14 | **The handoff document is stale.** | `HANDOFF.md` was refreshed 2026-11-09, before phases 8 to 9 and the portal. | Refresh it after this plan is accepted. |

### B3. Where AI and machine learning can help

Ordered by value for effort. Each has an evaluation metric, so it ships only if the number moves.

| Idea | What it improves | Data it needs | Approach | Effort | Measured by |
|---|---|---|---|---|---|
| **Model routing by stage** | Cost, latency | The evaluation set | Per-stage model setting; pick the cheapest model that keeps the 30-case verdicts | Small | Cost per trip at equal pass rate |
| **Deterministic retrieval as default** | Cost, latency, consistency | The evaluation set | The fallback retrieval becomes the main path; the agent handles hard requests only | Small | Pass rate, cost, seconds |
| **Persistent evidence cache** | Cost, Tavily credits | `verifications` (already logged) | Postgres cache with expiry (decision 11) | Small | Lookups per trip, cache hit rate |
| **Notability prior** | Ranking, the trip card's top cities, night splits | Wikidata sitelinks (free dump or API), Wikivoyage presence | A column per place and per catalogue city, blended into interest value | Small | Retrieval evaluation (nDCG on the labeled set) |
| **Cross-encoder re-ranker** | Retrieval quality | None new | `bge-reranker-base` (local, CPU) re-orders the top 50 hits per query | Medium | Retrieval evaluation |
| **Visit length estimates** | Pacing, realistic days | Wikivoyage text ("allow two hours"), OSM tags, place size | Extract once at build time with the cheap model (batch, half price), with category defaults as the fallback | Medium | Checker's time-fit, judge's pacing score |
| **Price estimates** | Budgets that mean something, per-leg budgets | Wikivoyage listing prices, OSM tags, a country price index | Rules plus a small regression to a price band per place, stored as estimates | Medium | Share of stops with a price; budget errors in the checker |
| **Night-split suggestion** | The multi-city question | Notability, interests, decision 10's country research | A scoring rule first; a learned model once trips give data | Small, then medium | How often travelers keep the suggestion |
| **Transfer estimates from research** | Transfer accuracy | `transfer_estimates` as it fills | Distance model first; a regression on collected findings later | Medium | Error against researched durations |
| **LLM-as-judge evaluation** | What the checker can't measure | Hand-scored plans (about 20) | A rubric prompt on the cheap model, calibrated against the hand scores | Medium | Agreement with the hand scores |
| **Multilingual embeddings** | Non-English cities (Tokyo, Kuala Lumpur) | Other-language Wikivoyage | Decision 10, answer 5's separate decision: a multilingual model (for example `bge-m3`) | Large | Retrieval evaluation on non-English cities |
| **Preference learning** | Personal ranking | Feedback the product doesn't collect yet (keep, remove, swap a stop) | Capture feedback first; learning to rank once there's enough | Large, later | Removal rate of planned stops |
| **Opening-hours anomaly checks** | Data quality | OSM hours, verification outcomes | Rules plus outlier detection for unlikely hours (a museum open at 03:00) | Small | Hours flagged, then confirmed wrong by verification |
| **Build-time forecasts** | The portal's estimates | `build_job_cities` timings | Regression on extract size and place counts, replacing the fixed ranges | Small | Forecast error |

### B4. How the work itself can improve

- **Evaluation as the gate for AI changes.** Every prompt or model change gets a capped paid run on
  the evaluation set (asked first) and a free replay in CI. Results are already listed in the portal
  (part 6).
- **A fixed monthly evaluation budget** (for example $10), so evaluation happens regularly without
  asking each time, with every run's cost reported.
- **Replay fixtures for multi-city**, recorded once, so most multi-city tests cost nothing.
- **CI takes about 10 minutes** (the full suite is about 5 of them). Splitting integration tests
  across two jobs would halve the wait as the suite grows.
- **Main's CI was red for weeks** before #65 fixed it. Make the backend check required for merging,
  so it can't happen silently again.

---

## Part C — Order of work

1. **Quick wins that multi-city multiplies** (each its own small PR):
   - the deterministic-retrieval arm, then model routing by stage (finding 1, 2)
   - the persistent evidence cache (finding 3)
   - recovery for stuck trips (finding 11)
   - the "N days" parsing rule (finding 10)
2. **Multi-city, steps 1 to 10 of A14,** including suggesting cities (step 7). The trip card's
   parts slot into step 9.
3. **Better plans for every trip:**
   - the walking cap and pace setting (findings 4 and 5)
   - visit lengths and price estimates (findings 6 and 7)
   - the notability prior and the re-ranker (finding 8)
   - evaluation cases for more cities and the judge (finding 9)
4. **Then:** transfer sources v2, decision 10's country and region broad plan, transit routing, and
   multilingual embeddings.

## Questions for the owner

1. **The fan-out (A5)** needs 3 or 4 workers instead of 2, about 1 GB of memory each. Fine on this
   machine? It matters for hosting costs too.
2. **The trip cap** becomes $0.60 per leg plus $0.30 per trip, so up to $3.30 for a 5-leg trip.
   Keep that ceiling, or lower it and lean on the cost findings first?
3. **Quick wins first (Part C, step 1),** before multi-city? They make each leg cheaper, and every
   saving is multiplied by the legs. The one paid evaluation run they need would be capped and asked
   for first.
4. **A monthly evaluation budget (B4):** OK to set one, and how much?
