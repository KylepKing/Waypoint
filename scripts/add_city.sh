#!/usr/bin/env bash
# Load a curated city end to end: download its OpenStreetMap extract (and the Wikivoyage dump if
# missing), run every pipeline step, then build and start its walking router.
#
#   scripts/add_city.sh charleston                      # descriptions as written: free
#   scripts/add_city.sh charleston --llm-descriptions   # model-rewritten descriptions (~$0.10+)
#   scripts/add_city.sh charleston --no-routing         # no walking graph: times are estimated
#   scripts/add_city.sh charleston --dry-run            # print the steps, run nothing
#   scripts/add_city.sh charleston --snapshot-date 2026-11-20
#
# The city needs an entry in backend/pipeline/cities.py first. Run from the repository root of the
# checkout that holds data/ (git-ignored), with Docker running. Every step is safe to re-run: a
# finished download or routing graph is reused, and the loaders update rather than duplicate.
set -euo pipefail

usage="usage: scripts/add_city.sh <city slug> [--llm-descriptions] [--no-routing] [--snapshot-date YYYY-MM-DD] [--dry-run]"
slug="${1:?$usage}"
shift
llm=0 routing=1 dry=0 snapshot=""
while [ $# -gt 0 ]; do
  case "$1" in
    --llm-descriptions) llm=1 ;;
    --no-routing) routing=0 ;;
    --dry-run) dry=1 ;;
    --snapshot-date) snapshot="${2:?$usage}"; shift ;;
    *) echo "$usage" >&2; exit 2 ;;
  esac
  shift
done

OSRM_IMAGE=ghcr.io/project-osrm/osrm-backend:v6.0.0
DUMP=enwikivoyage-latest-pages-articles.xml.bz2
DUMP_URL="https://dumps.wikimedia.org/enwikivoyage/latest/$DUMP"
export MSYS_NO_PATHCONV=1  # Git Bash on Windows: pass container paths through unchanged

step() { printf '\n== %s\n' "$*"; }
run() { echo "+ $*"; if [ "$dry" = 0 ]; then "$@"; fi; }
dev() { run docker compose run --rm -T dev "$@"; }

[ -f docker-compose.yml ] || { echo "run this from the repository root" >&2; exit 2; }

step "City entry"
fields=$(docker compose run --rm -T dev python -m backend.pipeline.cities "$slug" --fields | tr -d '\r' | tail -1)
read -r extract url graph <<<"$fields"
if [ "$extract" = "-" ] || [ "$url" = "-" ]; then
  echo "$slug has no extract or extract_url in backend/pipeline/cities.py" >&2
  exit 2
fi
echo "extract $extract, from $url; routing graph $graph"

step "Download"
raw="data/raw/$extract"
mkdir -p data/raw
if [ -f "$raw" ]; then
  echo "have $raw"
else
  built=$(curl -sIL "$url" | grep -i '^last-modified:' | tail -1 | cut -d' ' -f2- | tr -d '\r' || true)
  run curl -fL --retry 3 -o "$raw.part" "$url"
  run mv "$raw.part" "$raw"
  if [ "$dry" = 0 ]; then
    # The snapshot log: what was downloaded, from where, and when upstream built it.
    printf '| `%s` | %s | %s | %s | |\n' "$extract" "$url" "$(wc -c <"$raw" | tr -d ' ')" "${built:-unknown}" >>data/raw/SNAPSHOT.md
  fi
  if [ -z "$snapshot" ] && [ -n "$built" ]; then snapshot=$(date -u -d "$built" +%F); fi
fi
if [ ! -f "data/raw/$DUMP" ]; then
  run curl -fL --retry 3 -o "data/raw/$DUMP.part" "$DUMP_URL"
  run mv "data/raw/$DUMP.part" "data/raw/$DUMP"
fi
# Without a date from the download: the day the extract file was saved.
snapshot="${snapshot:-$(date -u -r "$raw" +%F 2>/dev/null || date -u +%F)}"
echo "snapshot date $snapshot"

step "Places, opening hours and aspect features"
dev python -m backend.pipeline.ingest_osm "$slug" --snapshot-date "$snapshot"
step "Aspect scores"
dev python -m backend.pipeline.aspects "$slug"
step "Descriptions"
if [ "$llm" = 1 ]; then
  dev python -m backend.pipeline.ingest_wikivoyage "$slug"
else
  dev python -m backend.pipeline.ingest_wikivoyage "$slug" --no-llm
fi
step "Search embeddings"
dev python -m backend.pipeline.embed "$slug"

if [ "$routing" = 1 ] && [ "$graph" != "-" ]; then
  step "Walking graph"
  if [ -f "data/osrm/$graph.osrm.mldgr" ]; then
    echo "have data/osrm/$graph.osrm"
  else
    run docker compose run --rm osrm-prepare "$graph"
  fi

  step "Walking router"
  main_graph=$(grep -E '^OSRM_GRAPH=' .env 2>/dev/null | cut -d= -f2 | tr -d '\r' || true)
  if [ "$graph" = "${main_graph:-louisiana-latest}" ]; then
    run docker compose --profile routing up -d osrm
  else
    # One router per region: its own container on the compose network, registered in .env.
    name="waypoint-osrm-$graph"
    host_data="$(pwd -W 2>/dev/null || pwd)/data/osrm"
    run docker rm -f "$name" >/dev/null 2>&1 || true
    run docker run -d --name "$name" --network waypoint_default --restart unless-stopped \
      -v "$host_data:/data/osrm:ro" "$OSRM_IMAGE" \
      osrm-routed --algorithm mld --max-table-size 1000 "/data/osrm/$graph.osrm"
    dev python -m backend.pipeline.routers add "$graph" "http://$name:5000"
    echo "Restart the API and worker so they see the new router: docker compose up -d api worker"
  fi
fi

step "Done"
dev python -m backend.pipeline.routers summary "$slug"
