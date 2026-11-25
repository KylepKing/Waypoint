"""Suggesting cities for a trip's open slots, in the worker (decision 13, A15).

"Tokyo and Osaka, plus two or three more": the trip's fixed cities are found in the catalogue (no
city is built), the country's research is read or fetched (backend/suggestions/research.py), its
cities are scored against the route and the traveler's interests (score.py), and one cheap model
call words the reasons (reasons.py). The harness gets a function of the trip's constraints and
ledger; this module builds it per trip from the worker's shared HTTP client and embedder.
"""

from collections.abc import Callable, Sequence
from typing import Any

import httpx
import psycopg

from backend.harness.constraints import TripConstraints
from backend.llm.gateway import ChatClient, Ledger
from backend.retrieval.repository import PlaceRepository
from backend.suggestions.reasons import write_reasons
from backend.suggestions.research import country_cities
from backend.suggestions.score import FixedCity, Suggestion, embed_missing, suggest

Suggest = Callable[[TripConstraints, Ledger], list[Suggestion]]


def suggester(
    http: httpx.Client,
    embed_query: Callable[[str], Sequence[float]],
    encode_documents: Callable[[list[str]], Sequence[Sequence[float]]],
) -> Callable[[psycopg.Connection[Any], ChatClient], Suggest]:
    """The worker's suggestion service: given a trip's work connection and recording client, a
    function from its constraints and ledger to suggested cities (best first, at most 8)."""

    def for_trip(conn: psycopg.Connection[Any], llm: ChatClient) -> Suggest:
        repo = PlaceRepository(conn)

        def run(c: TripConstraints, ledger: Ledger) -> list[Suggestion]:
            assert c.open_slots is not None
            fixed = []
            country = c.country
            for leg in c.legs:
                found = (
                    repo.catalog_city(leg.geonames_id)
                    if leg.geonames_id is not None
                    else repo.locate(leg.city, leg.country or country)
                )
                if found is not None:
                    fixed.append(FixedCity(found.geonames_id, found.name, found.lat, found.lon))
                    country = country or found.country
            if country is None:
                return []
            research = country_cities(conn, http, country)
            research = embed_missing(conn, research, encode_documents)
            conn.commit()
            vector = list(embed_query(", ".join(c.interests))) if c.interests else None
            loaded = _loaded(conn, [r.geonames_id for r in research], country)
            nights_left = c.nights - sum(leg.nights or 0 for leg in c.legs)
            picked = suggest(
                research,
                fixed=fixed,
                country=country,
                interests_vector=vector,
                nights_left=max(1, nights_left),
                slots=(c.open_slots.min, c.open_slots.max),
                exclude={f.geonames_id for f in fixed},
                loaded=loaded,
                interests=c.interests,
            )
            return write_reasons(llm, ledger, picked, c.interests)

        return run

    return for_trip


def _loaded(conn: psycopg.Connection[Any], ids: list[int], country: str) -> set[int]:
    """Which of these catalogue cities Waypoint already has loaded."""
    if not ids:
        return set()
    rows = conn.execute(
        "SELECT k.geonames_id FROM city_catalog k"
        " JOIN cities c ON c.country = k.country AND lower(c.name) = lower(k.name)"
        " WHERE k.geonames_id = ANY(%s) AND k.country = %s"
        " UNION SELECT s.geonames_id FROM city_sources s JOIN cities c ON c.slug = s.slug"
        " WHERE s.geonames_id = ANY(%s)",
        (ids, country, ids),
    ).fetchall()
    return {int(r[0]) for r in rows if r[0] is not None}
