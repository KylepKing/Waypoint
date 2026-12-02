"""What a place search asks for, and turning query text into a vector.

`PlaceQuery` is one search: optional meaning (text), optional area (a centre and radius),
categories, aspect floors ("quiet" means noise >= some score), and how many results. The agent
issues several per trip (one per interest, one for lodging, one for food); `merge` folds their
results together.

Query text is embedded with the same model as the stored documents, but *with* the bge query prefix
(decision 2): documents are embedded without it, queries with it. Getting that backwards silently
degrades results, so it lives here and nowhere else.
"""

import dataclasses
import hashlib
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

Category = str  # hotel | attraction | restaurant | venue


@dataclass(frozen=True)
class Area:
    lat: float
    lon: float
    radius_m: float


@dataclass(frozen=True)
class PlaceQuery:
    city: str  # cities.slug
    text: str | None = None  # what the places should be about; None for a purely spatial search
    categories: tuple[Category, ...] = ()  # empty: any category
    area: Area | None = None
    # aspect -> minimum score (-1..1, positive is better: quiet, walkable, good value)
    min_aspects: tuple[tuple[str, float], ...] = ()
    limit: int = 20
    # Places with no opening hours can't be scheduled (spec: retrieval rules). Hotels are where days
    # start and end, not visits, so they are exempt.
    require_hours: bool = True
    exclude_ids: tuple[str, ...] = ()
    include_ids: tuple[str, ...] = ()  # only these places (e.g. to fetch named ones)

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.area is not None and self.area.radius_m <= 0:
            raise ValueError("radius must be positive")


@dataclass(frozen=True)
class PlaceHit:
    id: str
    name: str
    category: Category
    lat: float
    lon: float
    similarity: float | None  # cosine similarity to the query text; None for a spatial search
    distance_m: float | None  # from the query's centre; None without an area
    description: str | None
    visit_min_minutes: int
    visit_max_minutes: int
    price_minor: int | None
    aspects: dict[str, float] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()  # why it was retrieved, for the explanation and the UI
    bar: bool = False  # a bar, pub, nightclub or beer garden: evenings only (decision 13)


def merge(*result_sets: Sequence[PlaceHit]) -> list[PlaceHit]:
    """De-duplicate hits from several queries by place id (spec: retrieval rules), keeping each
    place's best similarity and the union of its reasons, in first-seen order."""
    merged: dict[str, PlaceHit] = {}
    for hits in result_sets:
        for hit in hits:
            seen = merged.get(hit.id)
            if seen is None:
                merged[hit.id] = hit
                continue
            best = max(
                (s for s in (seen.similarity, hit.similarity) if s is not None), default=None
            )
            reasons = seen.reasons + tuple(r for r in hit.reasons if r not in seen.reasons)
            merged[hit.id] = dataclasses.replace(seen, similarity=best, reasons=reasons)
    return list(merged.values())


# --- query embeddings -----------------------------------------------------------------------------


class QueryEmbedder(Protocol):
    model: str

    def embed(self, text: str) -> list[float]: ...


class CachedEmbedder:
    """Embeds query text with the bge query prefix, caching by a hash of the text (spec: retrieval
    rules), so a repeated query costs nothing. `encode` is injected, so this module never imports
    the model library: the API process stays free of torch."""

    def __init__(
        self,
        model: str,
        prefix: str,
        encode: Callable[[str], Sequence[float]],
        max_entries: int = 2048,
        encode_documents: Callable[[list[str]], Sequence[Sequence[float]]] | None = None,
    ) -> None:
        self.model = model
        # The same model for documents (no prefix), batched: for building a city on demand.
        self.encode_documents = encode_documents
        self._prefix = prefix
        self._encode = encode
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._max = max_entries

    def embed(self, text: str) -> list[float]:
        prepared = f"{self._prefix} {text.strip()}" if self._prefix else text.strip()
        key = hashlib.sha256(f"{self.model}\0{prepared}".encode()).hexdigest()
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        vector = [float(x) for x in self._encode(prepared)]
        self._cache[key] = vector
        if len(self._cache) > self._max:
            self._cache.popitem(last=False)
        return vector


def local_embedder() -> CachedEmbedder:
    """The configured local model (decision 2). Needs the worker's pipeline dependencies."""
    from sentence_transformers import SentenceTransformer

    from backend.config import get_settings

    settings = get_settings()
    model = SentenceTransformer(settings.embedding_model, device="cpu")

    def encode(text: str) -> Sequence[float]:
        return model.encode(text, normalize_embeddings=True, show_progress_bar=False).tolist()  # type: ignore[no-any-return]

    def documents(texts: list[str]) -> Sequence[Sequence[float]]:
        vectors = model.encode(
            texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False
        )
        return [list(map(float, v)) for v in vectors]

    return CachedEmbedder(
        settings.embedding_model,
        settings.embedding_query_prefix,
        encode,
        encode_documents=documents,
    )
