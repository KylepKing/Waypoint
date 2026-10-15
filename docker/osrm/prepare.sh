#!/bin/sh
# Build the OSRM walking graph for one extract, once per city (and again after a new download).
#   docker compose run --rm osrm-prepare louisiana-latest
# Reads data/raw/<name>.osm.pbf and writes data/osrm/<name>.osrm*. All four steps must use the same
# profile, or osrm-routed fails with a cryptic mismatch error.
set -eu
name="${1:?usage: prepare.sh <extract name, without .osm.pbf>}"
profile=/opt/foot.lua

mkdir -p /data/osrm
cp "/data/raw/${name}.osm.pbf" "/data/osrm/${name}.osm.pbf"
osrm-extract -p "$profile" "/data/osrm/${name}.osm.pbf"
osrm-partition "/data/osrm/${name}.osrm"
osrm-customize "/data/osrm/${name}.osrm"
rm "/data/osrm/${name}.osm.pbf"
echo "ready: data/osrm/${name}.osrm"
