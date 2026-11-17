import json

from backend.llm.gateway import _result
from backend.names import name_score, normalize_name, spelling_score
from backend.pipeline.ingest_wikivoyage import description_request, osm_description
from backend.pipeline.wikivoyage import (
    Listing,
    PlaceRef,
    extract_listings,
    match,
    wikidata_tag,
)

PAGE = "New Orleans/French Quarter"
WIKITEXT = """
==Eat==
* {{eat
| name=Acme Oyster House | url=http://www.acmeoyster.com
| address=724 Iberville St | lat=29.954421 | long=-90.068844
| hours=Sun-Thu 11AM-10PM | price=
| content=Good '''oysters''' and other [[Louisiana|southern]] delights.
}}
* {{see | name=St. Louis Cathedral | alt=Cathedral-Basilica | lat= | long=
| content=The oldest cathedral in continuous use in the US. }}
* {{eat | name=No Content Cafe | lat=29.95 | long=-90.06 | content= }}
* {{flag|US}} {{marker|name=Not a listing}}
"""


def listing(name: str, lat: float | None = 29.9544, lon: float | None = -90.0688) -> Listing:
    return Listing(PAGE, "eat", name, "", lat, lon, "text")


# --- parsing -------------------------------------------------------------------------------------


def test_extract_listings_strips_markup_and_skips_empty() -> None:
    listings = extract_listings(PAGE, WIKITEXT)
    assert [li.name for li in listings] == ["Acme Oyster House", "St. Louis Cathedral"]
    acme, cathedral = listings
    assert acme.content == "Good oysters and other southern delights."
    assert (acme.lat, acme.lon, acme.kind) == (29.954421, -90.068844, "eat")
    assert (cathedral.lat, cathedral.lon, cathedral.alt) == (None, None, "Cathedral-Basilica")
    assert acme.url == "https://en.wikivoyage.org/wiki/New_Orleans/French_Quarter"


# --- name comparison -----------------------------------------------------------------------------


def test_normalize_name() -> None:
    assert normalize_name("The Café du Monde") == "cafe du monde"
    assert normalize_name("Robert's Bar & Liquor") == "roberts bar and liquor"
    assert normalize_name("Lafayette Cemetery #1") == "lafayette cemetery number 1"


def test_shortened_form_must_appear_word_for_word() -> None:
    assert name_score("Napoleon House", "Napoleon House Bar") == 100
    assert name_score("Bar", "Bar Tonique") < 85  # one word is never enough
    assert name_score("French Quarter Landmark Hotel", "Best Western French Quarter Hotel") < 85


def test_adjacent_places_may_share_words_in_any_form() -> None:
    assert name_score("The Roosevelt", "Roosevelt Hotel") < 85
    assert name_score("The Roosevelt", "Roosevelt Hotel", adjacent=True) == 100


def test_spelling_score_allows_variants_but_not_extra_words() -> None:
    assert spelling_score("Orpheum Theatre", "Orpheum Theater") >= 92
    assert spelling_score("Slice Pizzeria", "U-Slice Pizzeria") == 0


# --- matching ------------------------------------------------------------------------------------


def test_match_by_name_and_distance() -> None:
    acme = PlaceRef("acme", "Acme Oyster House", 29.9544, -90.0688)
    far_acme = PlaceRef("far", "Acme Oyster House", 29.9900, -90.0688)  # ~4km north
    assert match([listing("Acme Oyster House")], [acme, far_acme]) == {
        "acme": listing("Acme Oyster House")
    }


def test_no_match_beyond_radius() -> None:
    place = PlaceRef("p", "Acme Oyster House", 29.9600, -90.0688)  # ~620m away
    assert match([listing("Acme Oyster House")], [place]) == {}


def test_each_place_and_listing_used_once_best_score_wins() -> None:
    place = PlaceRef("p", "Acme Oyster House", 29.9544, -90.0688)
    exact, near = listing("Acme Oyster House"), listing("Acme Oyster Bar")
    assert match([near, exact], [place]) == {"p": exact}


def test_listing_without_coordinates_needs_one_unambiguous_place() -> None:
    no_coords = listing("Orpheum Theatre", None, None)
    one = PlaceRef("o", "Orpheum Theater", 29.95, -90.07)
    twin = PlaceRef("t", "Orpheum Theater", 29.97, -90.10)
    assert match([no_coords], [one]) == {"o": no_coords}
    assert match([no_coords], [one, twin]) == {}


def test_alt_name_is_tried() -> None:
    li = Listing(PAGE, "drink", "Parade", "Bourbon Pub", 29.9590, -90.0650, "text")
    place = PlaceRef("b", "Bourbon Pub", 29.9590, -90.0650)
    assert match([li], [place]) == {"b": li}


# --- descriptions --------------------------------------------------------------------------------


def test_osm_description() -> None:
    tags = {"amenity": "restaurant", "cuisine": "creole;sea_food", "addr:street": "Iberville St"}
    assert osm_description("Acme", "restaurant", tags, "New Orleans") == (
        "Acme is a restaurant serving creole, sea food on Iberville St in New Orleans."
    )
    assert osm_description("Zoo", "attraction", {"tourism": "zoo"}, "Lisbon") == (
        "Zoo is a zoo in Lisbon."
    )
    assert osm_description("Arts", "venue", {"amenity": "arts_centre"}, "Osaka").startswith(
        "Arts is an arts centre"
    )


def test_description_request_asks_for_structured_output() -> None:
    request = description_request("id-1", "Acme", listing("Acme"))
    assert request.custom_id == "id-1"
    assert request.body["response_format"]["json_schema"]["strict"] is True
    assert "model" not in request.body  # the batch names the model


def test_batch_result_parsing() -> None:
    ok = _result(
        {
            "custom_id": "a",
            "response": {
                "status_code": 200,
                "body": {
                    "choices": [{"message": {"content": json.dumps({"description": "Hi."})}}],
                    "usage": {"cost": 0.0004},
                },
            },
        }
    )
    assert (ok.content, ok.error, ok.cost_usd) == ('{"description": "Hi."}', None, 0.0004)

    failed = _result({"custom_id": "b", "error": {"message": "overloaded"}})
    assert failed.content is None and failed.error is not None


def test_tie_goes_to_the_fuller_listing() -> None:
    short = Listing(PAGE, "see", "St. Louis Cathedral", "", None, None, "Holds Mass.")
    full = Listing("New Orleans", "see", "St. Louis Cathedral", "", None, None, "The oldest " * 20)
    place = PlaceRef("c", "St. Louis Cathedral", 29.9580, -90.0637)
    assert match([short, full], [place]) == {"c": full}


def test_osm_description_names_the_place_city_not_a_fixed_one() -> None:
    cafe = {"amenity": "cafe", "addr:city": "Vila Nova de Gaia"}
    assert osm_description("Bar Azul", "restaurant", cafe, "Porto").endswith(
        "in Vila Nova de Gaia."
    )
    assert "New Orleans" not in osm_description("Park", "attraction", {"leisure": "park"}, "Porto")


def test_a_listings_wikidata_item_is_read_and_checked() -> None:
    wikitext = (
        "* {{see | name=Tower | wikidata=q123 | content=Old. }}\n"
        "* {{see | name=Gate | wikidata=not-an-item | content=Older. }}"
    )
    tower, gate = extract_listings(PAGE, wikitext)
    assert (tower.wikidata, gate.wikidata) == ("Q123", "")
    assert wikidata_tag({"wikidata": "Q9"}) == "Q9" and wikidata_tag(None) == ""


def test_the_same_wikidata_item_matches_whatever_the_names_and_comes_first() -> None:
    fado = Listing(PAGE, "see", "Fado Museum", "", None, None, "text", wikidata="Q123")
    museu = PlaceRef("m", "Museu do Fado", 29.9544, -90.0688, wikidata="Q123")
    namesake = PlaceRef("n", "Fado Museum", 29.9544, -90.0688)  # same name, no item
    assert match([fado], [namesake, museu]) == {"m": fado}

    twin = PlaceRef("t", "Fado Museum annex", 29.96, -90.07, wikidata="Q123")
    assert match([fado], [museu, twin]) == {}  # two places claim the item: not a match by it
