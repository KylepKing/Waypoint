"""The curated cities: the ones loaded by the offline pipeline. Adding one means adding an entry
here, then running scripts/add_city.sh <slug>, which downloads its extract and runs every step.

    python -m backend.pipeline.cities <slug>    # the entry as JSON (what add_city.sh reads)

Any other city is built on demand instead (backend/pipeline/on_demand.py)."""

import json
import sys
from dataclasses import asdict, dataclass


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

    @property
    def routing_graph(self) -> str | None:
        """The OSRM walking graph built from this city's extract (docker/osrm/prepare.sh). Cities
        cut from the same extract share it. None for an on-demand city: no graph, so walking times
        are estimated."""
        return None if self.extract is None else self.extract.removesuffix(".osm.pbf")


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


def main(argv: list[str] | None = None) -> int:
    """Print a city's entry as JSON, or with --fields its extract, URL and graph on one line
    (for scripts/add_city.sh)."""
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in CITIES or args[1:] not in ([], ["--fields"]):
        print(f"usage: python -m backend.pipeline.cities <{'|'.join(sorted(CITIES))}> [--fields]")
        return 2
    city = CITIES[args[0]]
    if args[1:] == ["--fields"]:
        print(city.extract or "-", city.extract_url or "-", city.routing_graph or "-")
    else:
        print(json.dumps({**asdict(city), "routing_graph": city.routing_graph}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
