import pytest

from backend.pipeline.osm_tags import line_feature_kind, place_category, point_feature_kinds


@pytest.mark.parametrize(
    ("tags", "category"),
    [
        ({"name": "Hotel Monteleone", "tourism": "hotel"}, "hotel"),
        ({"name": "India House", "tourism": "hostel"}, "hotel"),
        ({"name": "Ogden Museum", "tourism": "museum"}, "attraction"),
        ({"name": "Commander's Palace", "amenity": "restaurant"}, "restaurant"),
        ({"name": "Morning Call", "amenity": "cafe"}, "restaurant"),
        ({"name": "Preservation Hall", "amenity": "music_venue"}, "venue"),
        ({"name": "Lafitte's", "amenity": "bar"}, "venue"),
        ({"name": "Saenger Theatre", "amenity": "theatre"}, "venue"),
        # tourism outranks amenity
        ({"name": "Cafe du Monde", "amenity": "cafe", "tourism": "attraction"}, "attraction"),
        # landmarks tagged as churches and cemeteries
        (
            {
                "name": "Cathedral-Basilica of Saint Louis",
                "amenity": "place_of_worship",
                "historic": "church",
            },
            "attraction",
        ),
        (
            {"name": "Lafayette Cemetery Number 1", "landuse": "cemetery", "historic": "yes"},
            "attraction",
        ),
        ({"name": "Holt Cemetery", "landuse": "cemetery"}, None),
        ({"name": "Grace Church", "amenity": "place_of_worship"}, None),
        # parks and memorials only when notable
        ({"name": "City Park", "leisure": "park", "wikidata": "Q1094236"}, "attraction"),
        ({"name": "Pocket Park", "leisure": "park"}, None),
        ({"name": "A plaque", "historic": "memorial"}, None),
        ({"name": "Big memorial", "historic": "memorial", "wikidata": "Q1"}, "attraction"),
        # never places
        ({"amenity": "restaurant"}, None),
        ({"name": "Old Diner", "amenity": "restaurant", "disused": "yes"}, None),
        ({"name": "Walgreens", "shop": "chemist"}, None),
        ({"name": "Lot", "amenity": "parking"}, None),
    ],
)
def test_place_category(tags: dict[str, str], category: str | None) -> None:
    assert place_category(tags) == category


def test_point_features() -> None:
    assert point_feature_kinds({"amenity": "bar"}) == ["poi", "bar"]
    assert point_feature_kinds({"shop": "books"}) == ["poi"]
    assert point_feature_kinds({"amenity": "bench"}) == []
    assert point_feature_kinds({"highway": "bus_stop"}) == []


@pytest.mark.parametrize(
    ("highway", "kind"),
    [
        ("primary", "road_major"),
        ("motorway_link", "road_major"),
        ("footway", "footway"),
        ("pedestrian", "footway"),
        ("residential", None),
        ("", None),
    ],
)
def test_line_features(highway: str, kind: str | None) -> None:
    assert line_feature_kind({"highway": highway} if highway else {}) == kind
