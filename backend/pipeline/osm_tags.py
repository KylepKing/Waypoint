"""Which OSM objects become places, and which become aspect features. Pure functions of tags."""

from dataclasses import dataclass
from typing import Protocol

HOTEL_TOURISM = {"hotel", "motel", "guest_house", "hostel"}
ATTRACTION_TOURISM = {
    "attraction",
    "museum",
    "gallery",
    "viewpoint",
    "zoo",
    "aquarium",
    "theme_park",
}
ATTRACTION_HISTORIC = {"monument", "fort", "castle", "ship", "ruins", "battlefield", "church"}
# These are attractions only when notable (a Wikidata link): otherwise every pocket park and
# roadside plaque would be scheduled for an hour.
NOTABLE_ONLY_HISTORIC = {"memorial"}
NOTABLE_ONLY_LEISURE = {"park", "garden", "nature_reserve"}
RESTAURANT_AMENITY = {"restaurant", "cafe"}
VENUE_AMENITY = {
    "bar",
    "pub",
    "nightclub",
    "biergarten",
    "theatre",
    "arts_centre",
    "music_venue",
    "events_venue",
}

# Every POI-ish key counts toward walkability density, minus street furniture, which would make
# a block of benches look like a lively street.
POI_KEYS = ("amenity", "shop", "tourism", "leisure", "historic", "craft", "office")
NOT_A_POI = {
    "bench",
    "waste_basket",
    "waste_disposal",
    "recycling",
    "parking",
    "parking_space",
    "parking_entrance",
    "bicycle_parking",
    "motorcycle_parking",
    "vending_machine",
    "post_box",
    "telephone",
    "drinking_water",
    "shelter",
    "loading_dock",
    "grit_bin",
}
BAR_AMENITY = {"bar", "pub", "nightclub", "biergarten"}
MAJOR_ROAD = {"motorway", "trunk", "primary", "secondary"}
FOOTWAY = {"footway", "pedestrian"}


class Tags(Protocol):
    """A dict of tags, or pyosmium's TagList, which is read the same way without a copy."""

    def get(self, key: str, /) -> str | None: ...


@dataclass(frozen=True)
class Visit:
    min_minutes: int
    max_minutes: int


# Defaults agreed for Phase 2. Hotels are where a day starts and ends, not stops.
VISIT_MINUTES = {
    "restaurant": Visit(45, 90),
    "attraction": Visit(60, 120),
    "venue": Visit(90, 180),
    "hotel": Visit(0, 0),
}


def place_category(tags: Tags) -> str | None:
    """hotel | attraction | restaurant | venue, or None if the object is not a place we plan with.

    Tourism tags win over amenity ones, so a cafe tagged as an attraction is an attraction.
    Historic churches and cemeteries count (St. Louis Cathedral, Lafayette Cemetery No. 1); parks
    and memorials need a Wikidata link. Unnamed and disused objects are never places.
    """
    if not tags.get("name") or tags.get("disused") == "yes" or tags.get("abandoned") == "yes":
        return None
    tourism, amenity = tags.get("tourism"), tags.get("amenity")
    if tourism in HOTEL_TOURISM:
        return "hotel"
    if tourism in ATTRACTION_TOURISM:
        return "attraction"
    if amenity in RESTAURANT_AMENITY:
        return "restaurant"
    if amenity in VENUE_AMENITY:
        return "venue"
    historic, notable = tags.get("historic"), bool(tags.get("wikidata"))
    if historic in ATTRACTION_HISTORIC:
        return "attraction"
    if historic and (tags.get("landuse") == "cemetery" or amenity == "grave_yard"):
        return "attraction"
    if notable and (
        historic in NOTABLE_ONLY_HISTORIC or tags.get("leisure") in NOTABLE_ONLY_LEISURE
    ):
        return "attraction"
    return None


def point_feature_kinds(tags: Tags) -> list[str]:
    """Aspect feature kinds for a point (a node, or an area's centroid)."""
    kinds = []
    if any(tags.get(k) for k in POI_KEYS) and tags.get("amenity") not in NOT_A_POI:
        kinds.append("poi")
    if tags.get("amenity") in BAR_AMENITY:
        kinds.append("bar")
    return kinds


def line_feature_kind(tags: Tags) -> str | None:
    """Aspect feature kind for a way's line geometry."""
    highway = (tags.get("highway") or "").removesuffix("_link")
    if highway in MAJOR_ROAD:
        return "road_major"
    if highway in FOOTWAY:
        return "footway"
    return None
