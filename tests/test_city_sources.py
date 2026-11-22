"""Choosing a city's Geofabrik region and slug (backend/pipeline/city_sources.py). No network."""

from datetime import date

import pytest

from backend.pipeline.city_sources import DefineFailed, geofabrik_region, slug_for


def square(west: float, south: float, size: float, url: str) -> dict[str, object]:
    ring = [[west, south], [west + size, south], [west + size, south + size], [west, south + size],
            [west, south]]  # fmt: skip
    return {
        "type": "Feature",
        "properties": {"urls": {"pbf": url}},
        "geometry": {"type": "Polygon", "coordinates": [ring]},
    }


INDEX = {
    "features": [
        square(-100, 20, 40, "https://example.org/north-america/us-latest.osm.pbf"),
        square(-85, 30, 5, "https://example.org/north-america/us/georgia/georgia-latest.osm.pbf"),
    ]
}


def test_the_smallest_region_holding_the_city_wins() -> None:
    assert geofabrik_region(32.08, -81.09, INDEX) == (
        "georgia-latest.osm.pbf",
        "https://example.org/north-america/us/georgia/georgia-latest.osm.pbf",
    )
    assert geofabrik_region(45.0, -95.0, INDEX)[0] == "us-latest.osm.pbf"
    with pytest.raises(DefineFailed):
        geofabrik_region(51.5, 0.0, INDEX)


def test_slugs_are_ascii_and_tell_namesakes_apart() -> None:
    assert slug_for("Tórshavn", "FO", None, set()) == "torshavn-fo"
    assert slug_for("Portland", "US", "OR", {"portland-us"}) == "portland-or-us"


def test_geofabrik_latest_falls_back_to_last_weeks_dated_copies() -> None:
    from backend.jobs.builds import dated_extracts

    url = "https://download.geofabrik.de/north-america/us/rhode-island/rhode-island-latest.osm.pbf"
    dated = dated_extracts(url, today=date(2026, 11, 21))
    assert dated[0].endswith("/rhode-island/rhode-island-261120.osm.pbf") and len(dated) == 7
    assert dated_extracts("https://example.com/region-latest.osm.pbf") == []
