import pytest

from backend.retrieval.queries import Area, CachedEmbedder, PlaceHit, PlaceQuery, merge


def hit(pid: str, similarity: float | None, *reasons: str) -> PlaceHit:
    return PlaceHit(pid, pid, "venue", 0.0, 0.0, similarity, None, None, 60, 120, None, {}, reasons)


def test_merge_keeps_each_place_once_with_its_best_score_and_every_reason() -> None:
    jazz = [hit("a", 0.9, "matched: jazz"), hit("b", 0.7, "matched: jazz")]
    food = [hit("b", 0.8, "matched: creole food"), hit("c", 0.6, "matched: creole food")]
    merged = merge(jazz, food)
    assert [h.id for h in merged] == ["a", "b", "c"]
    b = merged[1]
    assert b.similarity == 0.8
    assert b.reasons == ("matched: jazz", "matched: creole food")


def test_merge_with_spatial_only_hits() -> None:
    (only,) = merge([hit("a", None, "within 500 m")], [hit("a", None, "within 500 m")])
    assert only.similarity is None and only.reasons == ("within 500 m",)


def test_embedder_adds_the_query_prefix_and_caches() -> None:
    seen: list[str] = []

    def encode(text: str) -> list[float]:
        seen.append(text)
        return [1.0, 0.0]

    embedder = CachedEmbedder("m", "Represent this:", encode)
    assert embedder.embed("  live jazz ") == [1.0, 0.0]
    assert embedder.embed("live jazz") == [1.0, 0.0]
    assert seen == ["Represent this: live jazz"]  # prefixed, and encoded once


def test_embedder_cache_is_bounded() -> None:
    calls: list[str] = []

    def encode(text: str) -> list[float]:
        calls.append(text)
        return [0.0]

    embedder = CachedEmbedder("m", "", encode, max_entries=2)
    for text in ("a", "b", "c", "a"):
        embedder.embed(text)
    assert calls == ["a", "b", "c", "a"]  # "a" was evicted by "c"


def test_query_validation() -> None:
    with pytest.raises(ValueError):
        PlaceQuery(city="x", limit=0)
    with pytest.raises(ValueError):
        PlaceQuery(city="x", area=Area(0, 0, 0))
