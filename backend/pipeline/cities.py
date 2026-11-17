"""The cities Waypoint knows how to ingest. Adding city #2 means adding an entry here."""

from dataclasses import dataclass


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
    ),
}
