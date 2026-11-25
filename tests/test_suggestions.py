"""Suggesting cities (plan A15) without the network or the database: reading a country article's
lists, scoring researched cities against the route and interests, and the reasons call with a
scripted model."""

from typing import Any

from backend.llm.gateway import ChatResult, Ledger, LLMUnavailable
from backend.suggestions.reasons import write_reasons
from backend.suggestions.research import ResearchCity, parse_listed
from backend.suggestions.score import FixedCity, suggest
from tests.harness.fake_llm import FakeLLM, as_json

COUNTRY_ARTICLE = """Japan is an island nation.
==Regions==
* [[Kansai]] - the old capital region
==Cities==
* {{marker|type=city|name=[[Tokyo]]|lat=35.68|long=139.69}} - the capital, near [[Mount Fuji]]
* [[Kyoto]] - the old capital, with [[Nara]] nearby
* [[Nara (city)|Nara]] - temples and deer
* [[File:Osaka.jpg]] [[Osaka]] - food
===Smaller===
* [[Kanazawa]]
==Other destinations==
* [[Mount Fuji]] - the mountain
* [[Kyoto]] - listed twice
==Get in==
* [[Narita Airport]]
"""


def test_parse_listed_takes_each_items_first_link_from_both_lists() -> None:
    assert parse_listed(COUNTRY_ARTICLE) == [
        ("Tokyo", "city"),
        ("Kyoto", "city"),
        ("Nara (city)", "city"),
        ("Osaka", "city"),
        ("Kanazawa", "city"),
        ("Mount Fuji", "other_destination"),
    ]


def city(
    gid: int,
    name: str,
    lat: float,
    lon: float,
    sitelinks: int,
    embedding: list[float],
    lead: str = "",
    listed_as: str = "city",
) -> ResearchCity:
    return ResearchCity(
        geonames_id=gid,
        name=name,
        region=None,
        lat=lat,
        lon=lon,
        population=100_000,
        listed_as=listed_as,
        rank=gid,
        sitelinks=sitelinks,
        lead=lead,
        embedding=embedding,
        wikivoyage_title=name,
        sources=[f"https://en.wikivoyage.org/wiki/{name}"],
    )


JAPAN = [
    city(1, "Tokyo", 35.68, 139.69, 250, [0.3, 0.7, 0.0]),
    city(2, "Osaka", 34.69, 135.50, 200, [0.4, 0.6, 0.0]),
    city(3, "Kyoto", 35.01, 135.77, 160, [0.9, 0.1, 0.0], "Thousands of Buddhist temples."),
    city(4, "Kyoto Hills", 35.10, 135.77, 30, [0.8, 0.2, 0.0], "A temple suburb."),
    city(5, "Nara", 34.68, 135.80, 110, [0.95, 0.05, 0.0], "Ancient temples and deer."),
    city(6, "Sapporo", 43.06, 141.35, 150, [0.1, 0.9, 0.0], "Beer and snow festivals."),
    city(7, "Sakai", 34.57, 135.48, 60, [0.5, 0.5, 0.0], "A port.", "other_destination"),
]
FIXED = [FixedCity(1, "Tokyo", 35.68, 139.69), FixedCity(2, "Osaka", 34.69, 135.50)]


def run(**overrides: Any) -> list[Any]:
    args: dict[str, Any] = {
        "fixed": FIXED,
        "country": "JP",
        "interests_vector": [1.0, 0.0, 0.0],
        "nights_left": 4,
        "slots": (2, 3),
        "exclude": set(),
        "loaded": set(),
        "interests": ["temples"],
    }
    return suggest(JAPAN, **{**args, **overrides})


def test_route_and_interests_prefer_the_cities_between_and_near() -> None:
    picks = run()
    names = [s.name for s in picks]
    assert {"Tokyo", "Osaka", "Sakai"}.isdisjoint(names)  # fixed, and a suburb of one
    assert names.index("Kyoto") < names.index("Sapporo")
    assert names.index("Nara") < names.index("Sapporo")
    assert not {"Kyoto", "Kyoto Hills"} <= set(names)  # 10 km apart: only one
    nara = picks[names.index("Nara")]
    assert nara.day_trip_from == "Osaka"
    assert nara.from_name == "Osaka"
    assert nara.matched == ["temples"]
    sapporo = picks[names.index("Sapporo")]
    assert sapporo.travel is not None and sapporo.travel.mode == "flight"
    assert sapporo.day_trip_from is None
    assert all(1 <= s.nights <= 3 for s in picks)


def test_exclude_and_loaded() -> None:
    picks = run(exclude={3}, loaded={5})
    by_name = {s.name: s for s in picks}
    assert "Kyoto" not in by_name
    assert "Kyoto Hills" in by_name  # no longer crowded out
    assert by_name["Nara"].loaded and by_name["Nara"].parts["loaded"] > 1
    assert not by_name["Sapporo"].loaded


class Broken:
    def chat(self, **kwargs: Any) -> ChatResult:
        raise LLMUnavailable("down")


def test_reasons_keep_only_known_cities_in_the_models_order() -> None:
    picks = run()
    nara, kyoto = (next(s for s in picks if s.name == n) for n in ("Nara", "Kyoto"))
    llm = FakeLLM(
        [
            as_json(
                {
                    "cities": [
                        {"geonames_id": nara.geonames_id, "reasons": "Deer.", "nights": 0},
                        {"geonames_id": 999, "reasons": "Made up.", "nights": 2},
                        {"geonames_id": kyoto.geonames_id, "reasons": "Temples.", "nights": 3},
                    ]
                }
            )
        ]
    )
    out = write_reasons(llm, Ledger(), picks, ["temples"])
    assert [(s.name, s.reasons, s.nights) for s in out] == [
        ("Nara", "Deer.", 1),
        ("Kyoto", "Temples.", 3),
    ]
    assert llm.sent[0]["purpose"] == "suggest"
    assert llm.sent[0]["response_format"]["json_schema"]["strict"] is True


def test_reasons_survive_a_failing_model() -> None:
    picks = run()
    assert write_reasons(Broken(), Ledger(), picks, ["temples"]) == picks
    assert write_reasons(FakeLLM([as_json({"oops": 1})]), Ledger(), picks, []) == picks
