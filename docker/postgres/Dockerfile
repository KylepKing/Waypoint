# No official image ships both pgvector and PostGIS, so add PostGIS on top of pgvector.
# This way round because the postgis/postgis pg16 images are frozen on Debian bullseye, which the
# Postgres apt repo has dropped; the pgvector image tracks a current Debian release.
FROM pgvector/pgvector:0.8.7-pg16-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-16-postgis-3 \
 && rm -rf /var/lib/apt/lists/*
