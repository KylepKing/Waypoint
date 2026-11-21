"""Write a curated city's entry from the world catalog, without touching code (decision 12, part 4).

    python -m backend.pipeline.city_sources define "Savannah" --country US
    python -m backend.pipeline.city_sources define --geonames-id 4221552
    scripts/add_city.sh savannah-us

`define` takes the catalog city (most populous match), then finds, all from free sources:

- **its extract:** the smallest Geofabrik region whose outline holds the city (Geofabrik's region
  index, kept in data/raw/ and refreshed monthly);
- **its boundary:** the OSM relation Nominatim gives for the city, stored by id, so loading never
  depends on matching a name and admin level (which failed for Charleston);
- **its Wikivoyage article** (backend/pipeline/wikivoyage_api.py);
- **its timezone** (from GeoNames) and, for US cities, the state's public holidays.

The entry is saved in city_sources; scripts/add_city.sh then builds the city.
"""

import argparse
import json
import re
import sys
import time as clock
import unicodedata
from pathlib import Path
from typing import Any

import httpx
import psycopg
import shapely
from shapely.geometry import shape

from backend.db.session import sync_database_url
from backend.pipeline import cities
from backend.pipeline.city_catalog import search
from backend.pipeline.ingest_osm import RAW_DATA
from backend.pipeline.on_demand import NOMINATIM_URL, user_agent
from backend.pipeline.wikivoyage import distance_m
from backend.pipeline.wikivoyage_api import WikivoyageUnavailable, find_article

GEOFABRIK_INDEX_URL = "https://download.geofabrik.de/index-v1.json"
INDEX_FILE = RAW_DATA / "geofabrik-index-v1.json"
INDEX_MAX_AGE_SECONDS = 30 * 24 * 3600
BOUNDARY_NEAR_M = 25_000  # Nominatim's result must be about this close to the catalog city


class DefineFailed(RuntimeError):
    pass


def geofabrik_region(lat: float, lon: float, index: dict[str, Any]) -> tuple[str, str]:
    """(extract file name, download URL) of the smallest region whose outline holds the point."""
    point = shapely.Point(lon, lat)
    best: tuple[float, str] | None = None
    for feature in index.get("features", []):
        url = ((feature.get("properties") or {}).get("urls") or {}).get("pbf")
        if not url or not feature.get("geometry"):
            continue
        outline = shape(feature["geometry"])
        if outline.contains(point) and (best is None or outline.area < best[0]):
            best = (outline.area, url)
    if best is None:
        raise DefineFailed(f"no Geofabrik region holds {lat}, {lon}")
    url = best[1]
    return url.rsplit("/", 1)[-1], url


def load_index(client: httpx.Client, path: Path = INDEX_FILE) -> dict[str, Any]:
    if not path.exists() or clock.time() - path.stat().st_mtime > INDEX_MAX_AGE_SECONDS:
        response = client.get(GEOFABRIK_INDEX_URL, follow_redirects=True, timeout=120)
        response.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def boundary(
    client: httpx.Client, name: str, country: str, lat: float, lon: float
) -> tuple[int, str] | None:
    """The OSM relation id and name Nominatim gives for the city, if it's an administrative
    boundary near the catalog's point; else None (the entry then falls back to name matching)."""
    response = client.get(
        NOMINATIM_URL,
        params={"city": name, "countrycodes": country.lower(), "format": "jsonv2", "limit": 5},
        headers={"User-Agent": user_agent()},
    )
    response.raise_for_status()
    for r in response.json():
        if r.get("osm_type") != "relation" or r.get("category", r.get("class")) != "boundary":
            continue
        if distance_m(lat, lon, float(r["lat"]), float(r["lon"])) <= BOUNDARY_NEAR_M:
            return int(r["osm_id"]), str(r.get("name") or name)
    return None


def slug_for(name: str, country: str, admin1: str | None, taken: set[str]) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    base = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-") or "city"
    slug = f"{base}-{country.lower()}"
    if slug in taken and admin1:
        slug = f"{base}-{admin1.lower()}-{country.lower()}"  # two Portlands in one country
    return slug


def define(conn: psycopg.Connection[Any], client: httpx.Client, catalog_row: tuple[Any, ...]):  # type: ignore[no-untyped-def]
    """Build and save the entry for one catalog city; returns it."""
    geonames_id, name, _region, country, _pop, lat, lon, timezone, admin1 = catalog_row
    extract, url = geofabrik_region(lat, lon, load_index(client))
    found = boundary(client, name, country, lat, lon)
    try:
        page = find_article(name, lat, lon, "", client, user_agent())
    except WikivoyageUnavailable:
        page = None
    taken = set(cities.known_slugs(conn))
    entry = cities.CityDefinition(
        slug=slug_for(name, country, admin1, taken),
        name=name,
        country=country,
        timezone=timezone,
        extract=extract,
        boundary_name=found[1] if found else name,
        boundary_admin_level="8",  # used only when there is no relation id
        holiday_subdivision=admin1 if country == "US" else None,
        extract_url=url,
        wikivoyage_page=page if page and page != name else None,
        boundary_osm_id=found[0] if found else None,
    )
    cities.save(conn, entry, geonames_id)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser("define", help="write a city's entry from the catalog")
    d.add_argument("name", nargs="?", help="the city's name, as in the catalog")
    d.add_argument("--country", help="ISO country code, e.g. US")
    d.add_argument("--geonames-id", type=int)
    args = parser.parse_args(argv)
    if not args.name and not args.geonames_id:
        parser.error("give a name or --geonames-id")
    with psycopg.connect(sync_database_url()) as conn, httpx.Client(timeout=30) as client:
        if args.geonames_id:
            rows = conn.execute(
                "SELECT geonames_id, name, region, country, population, lat, lon, timezone,"
                " admin1 FROM city_catalog WHERE geonames_id = %s",
                (args.geonames_id,),
            ).fetchall()
        else:
            rows = [
                r
                for r in search(conn, args.name, args.country)
                if r[1].lower() == args.name.lower()
            ]
        if not rows:
            print(
                "No such city in the catalog"
                " (load it with: python -m backend.pipeline.city_catalog load)",
                file=sys.stderr,
            )
            return 1
        try:
            entry = define(conn, client, rows[0])
        except (DefineFailed, httpx.HTTPError) as exc:
            print(f"Couldn't define it: {exc}", file=sys.stderr)
            return 1
    print(json.dumps({**entry.__dict__, "routing_graph": entry.routing_graph}, indent=1))
    print(f"\nSaved. Build it with: scripts/add_city.sh {entry.slug}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
