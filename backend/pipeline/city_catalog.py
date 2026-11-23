"""The world city catalog (decision 12, part 4): GeoNames' cities1000, every place with 1,000 or
more people or that is a seat of government (about 170,000), with their region names. The dev
portal's build picker searches it, and the trip card will, so small towns (Positano, Ronda,
Cinque Terre's villages) can be picked as well as big cities.

    python -m backend.pipeline.city_catalog load      # download (once) and load into city_catalog

GeoNames data is CC BY 4.0 (credited in CREDITS.md). Downloads are kept in data/raw/geonames/.
"""

import argparse
import io
import logging
import zipfile
from pathlib import Path
from typing import Any

import httpx
import psycopg

from backend.db.session import sync_database_url
from backend.pipeline.ingest_osm import RAW_DATA

logger = logging.getLogger(__name__)

CITIES = "cities1000"  # GeoNames also has cities500, cities5000 and cities15000
CITIES_URL = f"https://download.geonames.org/export/dump/{CITIES}.zip"
ADMIN1_URL = "https://download.geonames.org/export/dump/admin1CodesASCII.txt"
FOLDER = RAW_DATA / "geonames"


def download(client: httpx.Client, folder: Path = FOLDER) -> tuple[Path, Path]:
    """The two GeoNames files, downloaded once."""
    folder.mkdir(parents=True, exist_ok=True)
    cities, admin1 = folder / f"{CITIES}.txt", folder / "admin1CodesASCII.txt"
    if not cities.exists():
        archive = client.get(CITIES_URL, follow_redirects=True)
        archive.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(archive.content)) as z:
            cities.write_bytes(z.read(f"{CITIES}.txt"))
    if not admin1.exists():
        response = client.get(ADMIN1_URL, follow_redirects=True)
        response.raise_for_status()
        admin1.write_bytes(response.content)
    return cities, admin1


def parse(cities: Path, admin1: Path) -> list[tuple[Any, ...]]:
    """Rows for city_catalog: id, name, ascii name, country, admin1 code, region, lat, lon,
    population, timezone (GeoNames' tab-separated columns)."""
    regions: dict[str, str] = {}
    for line in admin1.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            regions[parts[0]] = parts[1]  # "US.SC" -> "South Carolina"
    rows = []
    for line in cities.read_text(encoding="utf-8").splitlines():
        f = line.split("\t")
        if len(f) < 18:
            continue
        country, code = f[8], f[10] or None
        rows.append(
            (
                int(f[0]),
                f[1],
                f[2],
                country,
                code,
                regions.get(f"{country}.{code}") if code else None,
                float(f[4]),
                float(f[5]),
                int(f[14] or 0),
                f[17],
            )
        )
    return rows


def load(conn: psycopg.Connection[Any], rows: list[tuple[Any, ...]]) -> int:
    """Replace the catalog with these rows."""
    conn.execute("TRUNCATE city_catalog")
    with conn.cursor().copy(
        "COPY city_catalog (geonames_id, name, ascii_name, country, admin1, region, lat, lon,"
        " population, timezone) FROM STDIN"
    ) as copy:
        for row in rows:
            copy.write_row(row)
    return len(rows)


def search(
    conn: psycopg.Connection[Any], text: str, country: str | None = None, limit: int = 20
) -> list[tuple[Any, ...]]:
    """Catalog cities whose name starts with `text` (accents ignored), most populous first."""
    term = text.strip().lower()
    return list(
        conn.execute(
            "SELECT geonames_id, name, region, country, population, lat, lon, timezone, admin1"
            " FROM city_catalog WHERE (lower(ascii_name) LIKE %(t)s OR lower(name) LIKE %(t)s)"
            " AND (%(c)s::text IS NULL OR country = %(c)s)"
            " ORDER BY population DESC LIMIT %(n)s",
            {
                "t": term.replace("%", "") + "%",
                "c": country.upper() if country else None,
                "n": limit,
            },
        ).fetchall()
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("command", choices=["load"])
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with httpx.Client(timeout=120) as client:
        rows = parse(*download(client))
    with psycopg.connect(sync_database_url()) as conn:
        logger.info("loaded %d cities into city_catalog", load(conn, rows))


if __name__ == "__main__":
    main()
