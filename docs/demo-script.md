# Demo script

A walkthrough of about five minutes that shows what Waypoint does and what makes it trustworthy.
Each trip in it spends real money on model calls (about $0.15–0.35 each), so rehearse sparingly.

## Before the demo

1. Start everything and check it's healthy:

   ```bash
   docker compose --profile routing up -d --build api worker osrm
   curl http://127.0.0.1:8000/health
   pnpm --dir frontend dev
   ```

2. **Build any on-demand city you'll show ahead of time.** A first build takes a few minutes on
   public OpenStreetMap servers, too long to wait for live. Then the demo trip there is fast, and
   you can still show that the city was built from scratch:

   ```bash
   docker compose run --rm worker python -m backend.pipeline.on_demand "Lisbon, Portugal"
   ```

3. Open <http://localhost:5173> in a wide window, so the map sits beside the itinerary.

## 1. The request (30 s)

Type, or click the "Jazz & Creole" example:

> 4 days in New Orleans for two in mid-October, under $1,800. Live jazz every night, great Creole
> food and one good museum. Somewhere quiet to sleep; we'd rather walk than drive.

Say: it's written the way you'd text a friend; there's no form. Point at the four promises under the
box. Each is something the rest of the demo shows.

## 2. Watching it plan (45–60 s)

Click **Plot my trip**. Narrate the stage rail as it fills in:

- **Read your request**: the model turns the words into constraints ("New Orleans · 4 nights from
  Oct 15").
- **Find places**: an agent searches by meaning and location, with tools, not from memory.
- **Check live**: current hours and closures, read from the web and only acted on when sources agree.
- **Plan the days**: a solver, not the model, fits stops to opening hours, walking times and budget.
- **Write it up**: the model explains the plan it was given.

Point at the activity feed: every step is visible, nothing happens behind a spinner.

## 3. The itinerary (90 s)

Click **Open itinerary**.

- **Map and list together**: hover a stop and its pin lights up. The dashed line is the day's
  order; the ring is a ten-minute walk from the hotel.
- **Day tabs**: each day has its own route.
- **Why each place**: the chips ("matched: live jazz") are the search's own reasons.
- **Honesty labels**: "checked live" where a check confirmed the place; a flag in plain words where
  something may have changed, with links to the sources; the budget in your own currency.
- **The explanation** at the top only restates what the solver decided.

## 4. A city it had never seen (45 s)

Request a trip to the city you built beforehand, e.g.:

> A slow long weekend in Lisbon: coffee, bookshops, a viewpoint, nothing before 10am, €700 for one.

Point out:

- prices in euros, with your home currency beside them, and the exchange-rate credit;
- the **"Walking times are estimates"** banner: there are no walking routes for this city yet, and
  the plan says so instead of pretending;
- stops flagged **hours unconfirmed**: OpenStreetMap had no hours for them, so they're planned at
  typical hours for their kind of place and the traveler is told to check.

(If the audience asks how it got the city: the progress screen's "Map the city" stage appears
whenever a city is built during a request.)

## 5. When it can't, it says so (30 s)

Ask for something impossible, e.g. a long list of must-sees on a tiny budget. Waypoint answers
**"We couldn't fit every constraint"** and names the one in the way, instead of inventing a plan.

Optional, to show degradation: stop the router (`docker compose stop osrm`) and plan a New Orleans
trip. The plan still arrives, marked degraded, with walks estimated and the banner saying why.
Restart it afterwards (`docker compose --profile routing up -d osrm`).

## 6. The evidence (30 s)

Open the latest `eval/results/<run>/report.html`. The same requests went to three planners, scored
by one checker:

- **baseline**: a model alone. It invents places.
- **baseline_rag**: a model given Waypoint's search results. Far fewer invented places, but no
  solver to keep it inside opening hours and budget.
- **waypoint**: the full pipeline.

Close on the pass-rate chart.
