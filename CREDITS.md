# Credits and licences

What Waypoint is built from, the licence or terms each comes under, and what that asks of us. Where
the app shows attribution is noted, so a change to the interface keeps it. This is a summary of our
understanding, not legal advice; each source's own terms are linked and are what count.

## Data

| Source | Used for | Licence / terms | What it asks, and where we do it |
|---|---|---|---|
| [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors | Places, opening hours, streets and footways, the walking graph | [ODbL 1.0](https://opendatacommons.org/licenses/odbl/) | Credit "© OpenStreetMap contributors" wherever the data is shown: the request screen's footer, the itinerary's credits, the map's attribution control. A public database derived from it would have to be shared under the ODbL too. |
| [Geofabrik](https://download.geofabrik.de/) extracts | Curated cities' OSM downloads (`data/raw/`) | OSM data, ODbL | As OpenStreetMap. |
| Transit agencies' GTFS timetables | Public transport routes (`docker/transit`) | Each feed's own licence, recorded with the city's network (`data/transit/<city>/`) | Credit the publishers: the itinerary shows "Timetables: …" under every transit suggestion. Each licence must be checked for commercial use before launch [VERIFY]. |
| [Mobility Database](https://mobilitydatabase.org/) catalogue | Finding which GTFS feeds cover a city (`feeds_v2.csv`) | MobilityData's terms [VERIFY] | Downloaded at most daily. |
| [Overpass API](https://wiki.openstreetmap.org/wiki/Overpass_API) public servers | On-demand city builds | Shared, free; usage policy | One query at a time, retries spaced out (`backend/pipeline/on_demand.py`). |
| [Nominatim](https://operations.osmfoundation.org/policies/nominatim/) | Finding the city a request names | OSMF usage policy | At most one request a second, an identifying User-Agent (`API_CONTACT` adds a contact), results cached (the city is saved). |
| [Wikivoyage](https://en.wikivoyage.org/) | Place descriptions | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) | Credit and link the page with the text: every Wikivoyage description keeps its page URL (`places.description_source_url`) and the itinerary shows "Wikivoyage (CC BY-SA)" linked beside it. Adapted text is shared under the same licence. |
| [GeoNames](https://www.geonames.org/) `cities1000` | The world city catalog the dev portal searches (`city_catalog`) | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | Credit GeoNames: here, and wherever catalog data is shown publicly. |
| [Geofabrik region index](https://download.geofabrik.de/) | Finding which extract holds a city (`city_sources define`) | Free | Downloaded at most monthly (`data/raw/geofabrik-index-v1.json`). |
| [Wikidata](https://www.wikidata.org/) | Finding a city's Wikivoyage article; matching listings to places | [CC0](https://creativecommons.org/publicdomain/zero/1.0/) | Nothing required. |
| [ExchangeRate-API](https://www.exchangerate-api.com/docs/free) open access | Daily exchange rates | Free with attribution; no redistribution | Show "Rates By Exchange Rate API" linked wherever a converted amount appears: the itinerary's credits. Rates are stored for our own conversions only, never served raw. |

## Services

| Service | Used for | Terms | Notes |
|---|---|---|---|
| [CARTO basemaps](https://carto.com/basemaps/apikey) | Map tiles (Voyager) | Free key: up to 1M requests a month for commercial use | Credit "© OpenStreetMap contributors © CARTO" (the map's attribution control). Capped internally at 980,000 a month (`MAP_TILE_MONTHLY_LIMIT`). A launch provider is still to be chosen (DECISIONS.md decision 7). |
| [OpenStreetMap tiles](https://operations.osmfoundation.org/policies/tiles/) | Map tiles when no provider is configured | Tile usage policy: light use, not a public site | Development only. |
| [OpenRouter](https://openrouter.ai/) | Model calls (Claude) | Paid, per call | Capped per trip and per evaluation run. |
| [Tavily](https://tavily.com/) | Web searches for live hour checks | Paid API | Pages read through an isolated extractor; only extracted facts are kept, never page text. |

## Software and models

| Component | Licence |
|---|---|
| [OSRM](https://github.com/Project-OSRM/osrm-backend) (walking routes) | BSD-2-Clause |
| [MOTIS](https://github.com/motis-project/motis) (public transport routes, self-hosted) | MIT |
| [OR-Tools](https://github.com/google/or-tools) (solvers) | Apache-2.0 |
| [BAAI bge-base-en-v1.5](https://huggingface.co/BAAI/bge-base-en-v1.5) (search embeddings, run locally) | MIT |
| [PostgreSQL](https://www.postgresql.org/about/licence/), [PostGIS](https://postgis.net/) (GPL-2.0, used as a separate server), [pgvector](https://github.com/pgvector/pgvector) | PostgreSQL / GPL-2.0 / PostgreSQL |
| [MapLibre GL JS](https://github.com/maplibre/maplibre-gl-js) | BSD-3-Clause |
| [React](https://react.dev/), [TanStack Query](https://tanstack.com/query), [Tailwind CSS](https://tailwindcss.com/), [Vite](https://vite.dev/), [lucide](https://lucide.dev/) icons | MIT / MIT / MIT / MIT / ISC |
| Fonts: Fraunces, Instrument Sans, JetBrains Mono (self-hosted via @fontsource) | SIL Open Font License 1.1 |
| [holidays](https://github.com/vacanza/holidays), [timezonefinder](https://github.com/jannikmi/timezonefinder), [Babel](https://babel.pocoo.org/) (CLDR currency data) | MIT / MIT / BSD-3-Clause (CLDR: Unicode licence) |

Python and JavaScript dependencies are listed in `pyproject.toml` / `uv.lock` and
`frontend/package.json` / `frontend/pnpm-lock.yaml`.
