"""The curated cities: the ones loaded by the offline pipeline, and what each needs to be built.

Entries live in the database (`city_sources`, decision 12), so adding a city never needs a pull
request: `python -m backend.pipeline.city_sources define "Savannah" --country US` writes one from
the world city catalog, then `scripts/add_city.sh <slug>` builds it. The first two cities are also
built in below, as a fallback for a fresh database; a database entry with the same slug wins.

    python -m backend.pipeline.cities <slug>    # the entry as JSON (what add_city.sh reads)

Any other city is built on demand instead (backend/pipeline/on_demand.py)."""

import json
import sys
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class CityDefinition:
    slug: str
    name: str
    country: str  # ISO 3166-1 alpha-2
    timezone: str  # IANA
    extract: str | None  # Geofabrik extract filename under data/raw/; None: built on demand
    # The OSM administrative boundary that defines "the city" (decision: Orleans Parish).
    boundary_name: str
    boundary_admin_level: str
    # Public holidays for `PH` in opening_hours: the holidays package's country and subdivision.
    holiday_subdivision: str | None
    # Where the extract is downloaded from (Geofabrik); None for one built on demand.
    extract_url: str | None = None
    # The city's English Wikivoyage article, when it isn't simply `name` (US cities are often
    # disambiguated: "Charleston (South Carolina)").
    wikivoyage_page: str | None = None
    # The boundary's OSM relation id. When set, the boundary is found by it instead of by name and
    # admin level, which a city's own boundary doesn't always match (Charleston).
    boundary_osm_id: int | None = None

    @property
    def routing_graph(self) -> str | None:
        """The OSRM walking graph built from this city's extract (docker/osrm/prepare.sh). Cities
        cut from the same extract share it. None for an on-demand city: no graph, so walking times
        are estimated."""
        return None if self.extract is None else self.extract.removesuffix(".osm.pbf")


# Built-in entries: the fallback for a database without them.
CITIES = {
    "new-orleans": CityDefinition(
        slug="new-orleans",
        name="New Orleans",
        country="US",
        timezone="America/Chicago",
        extract="louisiana-latest.osm.pbf",
        boundary_name="Orleans Parish",
        boundary_admin_level="6",
        holiday_subdivision="LA",  # includes Mardi Gras
        extract_url="https://download.geofabrik.de/north-america/us/louisiana/louisiana-latest.osm.pbf",
    ),
    "charleston": CityDefinition(
        slug="charleston",
        name="Charleston",
        country="US",
        timezone="America/New_York",
        extract="south-carolina-latest.osm.pbf",
        # Charleston County: the city's own boundary doesn't assemble into an area in the
        # south-carolina extract (only "North Charleston" and the county do). The county also takes
        # in Mount Pleasant and the beach islands, which travelers to Charleston visit anyway.
        boundary_name="Charleston County",
        boundary_admin_level="6",
        holiday_subdivision="SC",
        extract_url="https://download.geofabrik.de/north-america/us/south-carolina/south-carolina-latest.osm.pbf",
        wikivoyage_page="Charleston (South Carolina)",
    ),
}

_COLUMNS = (
    "slug, name, country, timezone, extract, boundary_name, boundary_admin_level,"
    " holiday_subdivision, extract_url, wikivoyage_page, boundary_osm_id"
)


def city_definition(slug: str, conn: Any | None = None) -> CityDefinition:
    """The city's entry: from the database when it has one, else built in. KeyError if neither."""
    row = _row(slug, conn)
    if row is not None:
        return CityDefinition(*row)
    if slug in CITIES:
        return CITIES[slug]
    raise KeyError(f"no city entry {slug!r}; known: {', '.join(known_slugs(conn))}")


def known_slugs(conn: Any | None = None) -> list[str]:
    stored = [r[0] for r in _query("SELECT slug FROM city_sources", (), conn)]
    return sorted({*CITIES, *stored})


def save(conn: Any, city: CityDefinition, geonames_id: int | None = None) -> None:
    """Write (or replace) a city's entry."""
    values = asdict(city)
    conn.execute(
        f"INSERT INTO city_sources ({_COLUMNS}, geonames_id) VALUES"
        " (%(slug)s, %(name)s, %(country)s, %(timezone)s, %(extract)s, %(boundary_name)s,"
        " %(boundary_admin_level)s, %(holiday_subdivision)s, %(extract_url)s,"
        " %(wikivoyage_page)s, %(boundary_osm_id)s, %(geonames_id)s)"
        " ON CONFLICT (slug) DO UPDATE SET name = EXCLUDED.name, country = EXCLUDED.country,"
        " timezone = EXCLUDED.timezone, extract = EXCLUDED.extract,"
        " boundary_name = EXCLUDED.boundary_name,"
        " boundary_admin_level = EXCLUDED.boundary_admin_level,"
        " holiday_subdivision = EXCLUDED.holiday_subdivision, extract_url = EXCLUDED.extract_url,"
        " wikivoyage_page = EXCLUDED.wikivoyage_page, boundary_osm_id = EXCLUDED.boundary_osm_id,"
        " geonames_id = EXCLUDED.geonames_id",
        {**values, "geonames_id": geonames_id},
    )


def _row(slug: str, conn: Any | None) -> tuple[Any, ...] | None:
    rows = _query(f"SELECT {_COLUMNS} FROM city_sources WHERE slug = %s", (slug,), conn)
    return tuple(rows[0]) if rows else None


def _query(sql: str, params: tuple[Any, ...], conn: Any | None) -> list[Any]:
    if conn is not None:
        return list(conn.execute(sql, params).fetchall())
    import psycopg

    from backend.db.session import sync_database_url

    try:
        with psycopg.connect(sync_database_url()) as own:
            return list(own.execute(sql, params).fetchall())
    except psycopg.Error:
        return []  # no database (or not migrated): the built-in entries still work


def main(argv: list[str] | None = None) -> int:
    """Print a city's entry as JSON, or with --fields its extract, URL and graph on one line
    (for scripts/add_city.sh)."""
    args = sys.argv[1:] if argv is None else argv
    if not args or args[1:] not in ([], ["--fields"]):
        print("usage: python -m backend.pipeline.cities <slug> [--fields]")
        return 2
    try:
        city = city_definition(args[0])
    except KeyError as exc:
        print(exc.args[0], file=sys.stderr)
        return 2
    if args[1:] == ["--fields"]:
        print(city.extract or "-", city.extract_url or "-", city.routing_graph or "-")
    else:
        print(json.dumps({**asdict(city), "routing_graph": city.routing_graph}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
