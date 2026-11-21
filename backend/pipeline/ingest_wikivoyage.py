"""Give every place a description: Wikivoyage prose where a listing matches, OSM tags otherwise.

    python -m backend.pipeline.ingest_wikivoyage new-orleans

Matched listings are rewritten by the cheap model into a short neutral description, through
OpenRouter's Batch API at half price when the model supports it (see backend/llm/gateway.py).
Places that already have a Wikivoyage description from an earlier run are not sent again; pass
--refresh to redo them. If a batch run is interrupted, rerun with --resume-batch <id> (the id is
logged at submission) rather than paying twice.

Wikivoyage text is CC BY-SA 4.0: every derived description keeps its source page URL.
"""

import argparse
import json
import logging
from collections import Counter
from collections.abc import Mapping
from typing import Any

import psycopg

from backend import spend
from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.llm.gateway import BatchRequest, run_chat_requests
from backend.pipeline.cities import city_definition
from backend.pipeline.ingest_osm import RAW_DATA
from backend.pipeline.wikivoyage import (
    Listing,
    PlaceRef,
    city_pages,
    extract_listings,
    match,
    wikidata_tag,
)

logger = logging.getLogger(__name__)

DUMP = "enwikivoyage-latest-pages-articles.xml.bz2"

SYSTEM_PROMPT = """\
You turn a Wikivoyage travel-guide listing into a short description for a trip planner.

Write 1-3 sentences, in a neutral third-person voice, saying what the place is and what it is known
for. Use only facts from the listing. Leave out prices, opening hours, phone numbers, directions,
booking advice, first-person remarks and anything time-sensitive ("recently reopened", "this year").
"""

RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {
        "name": "place_description",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"description": {"type": "string"}},
            "required": ["description"],
            "additionalProperties": False,
        },
    },
}


def description_request(place_id: Any, place_name: str, listing: Listing) -> BatchRequest:
    return BatchRequest(
        custom_id=str(place_id),
        body={
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": f"Place: {place_name}\n\nListing:\n{listing.content}",
                },
            ],
            "max_tokens": 300,
            "response_format": RESPONSE_FORMAT,
        },
    )


def osm_description(name: str, category: str, tags: Mapping[str, str], city: str) -> str:
    """A plain description from OSM tags, for places with no Wikivoyage listing. `city` is the
    city's display name, used unless the place's own address names another."""
    kind = next(
        (tags[k] for k in ("tourism", "amenity", "historic", "leisure") if tags.get(k)), category
    ).replace("_", " ")
    if kind in ("yes", "attraction"):
        kind = category
    article = "an" if kind[:1] in "aeiou" else "a"
    text = f"{name} is {article} {kind}"
    if cuisine := tags.get("cuisine"):
        text += " serving " + ", ".join(c.strip().replace("_", " ") for c in cuisine.split(";"))
    if street := tags.get("addr:street"):
        text += f" on {street}"
    text += f" in {tags.get('addr:city') or city}."
    if extra := tags.get("description"):
        text += f" {extra.rstrip('.')}."
    return text


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("city", help="a city slug (backend/pipeline/cities.py)")
    parser.add_argument("--refresh", action="store_true", help="re-describe matched places")
    parser.add_argument("--resume-batch", help="collect an already-submitted batch by id")
    parser.add_argument("--no-llm", action="store_true", help="store listing text as written")
    parser.add_argument("--dry-run", action="store_true", help="report matches; write nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        city = city_definition(args.city)
    except KeyError as exc:
        raise SystemExit(exc.args[0]) from None
    listings = [
        listing
        for title, text in city_pages(RAW_DATA / DUMP, city.wikivoyage_page or city.name)
        for listing in extract_listings(title, text)
    ]
    logger.info("Wikivoyage listings for %s: %d", city.name, len(listings))

    with psycopg.connect(sync_database_url()) as conn:
        row = conn.execute("SELECT id FROM cities WHERE slug = %s", (city.slug,)).fetchone()
        if row is None:
            raise SystemExit(f"{city.slug} is not loaded; run ingest_osm first")
        places = conn.execute(
            """
            SELECT id, name, category, osm_tags, description_source,
                   ST_Y(location::geometry), ST_X(location::geometry)
            FROM places WHERE city_id = %s
            """,
            (row[0],),
        ).fetchall()

        refs = [PlaceRef(p[0], p[1], p[5], p[6], wikidata_tag(p[3])) for p in places]
        matched = match(listings, refs)
        by_id = {p[0]: p for p in places}
        logger.info("matched %d of %d places to a listing", len(matched), len(places))
        if args.dry_run:
            report_matches(matched, by_id, listings)
            return

        to_describe = {
            pid: listing
            for pid, listing in matched.items()
            if args.refresh or by_id[pid][4] != "wikivoyage"
        }
        descriptions, cost = describe(to_describe, by_id, args.no_llm, args.resume_batch)
        spend.record(
            conn, service="openrouter", purpose="build", cost_usd=cost, detail={"city": city.slug}
        )

        outcome: Counter[str] = Counter()
        with conn.cursor() as cur:
            for pid, (name, category, tags, source) in (
                (p[0], (p[1], p[2], p[3], p[4])) for p in places
            ):
                if pid in descriptions:
                    text, url = descriptions[pid], matched[pid].url
                    cur.execute(
                        "UPDATE places SET description = %s, description_source = 'wikivoyage',"
                        " description_source_url = %s WHERE id = %s",
                        (text, url, pid),
                    )
                    outcome["wikivoyage (new)"] += 1
                elif pid in matched and source == "wikivoyage":
                    outcome["wikivoyage (kept)"] += 1
                else:
                    cur.execute(
                        "UPDATE places SET description = %s, description_source = 'osm',"
                        " description_source_url = NULL WHERE id = %s",
                        (osm_description(name, category, tags, city.name), pid),
                    )
                    outcome["osm"] += 1
    logger.info("descriptions: %s", dict(outcome))


def report_matches(
    matched: dict[Any, Listing], places: dict[Any, tuple[Any, ...]], listings: list[Listing]
) -> None:
    by_category = Counter(places[pid][2] for pid in matched)
    totals = Counter(p[2] for p in places.values())
    for category in sorted(totals):
        logger.info("  %-10s %d of %d", category, by_category[category], totals[category])
    used = {id(li) for li in matched.values()}
    logger.info("unmatched listings: %d", sum(id(li) not in used for li in listings))
    for pid, listing in list(matched.items())[:25]:
        logger.info("  %-40s <- %s (%s)", places[pid][1][:40], listing.name, listing.page)


def describe(
    to_describe: dict[Any, Listing],
    places: dict[Any, tuple[Any, ...]],
    no_llm: bool,
    resume_batch: str | None,
) -> tuple[dict[Any, str], float]:
    """place id -> description, from the LLM, falling back to the listing text on any failure;
    and what the model calls cost."""
    fallback = {pid: listing.content for pid, listing in to_describe.items()}
    if no_llm or not to_describe:
        return fallback, 0.0
    requests = [description_request(pid, places[pid][1], li) for pid, li in to_describe.items()]
    results = run_chat_requests(
        get_settings().llm_model_cheap,
        requests,
        resume_batch_id=resume_batch,
        on_submitted=lambda batch_id: logger.info(
            "batch id %s (rerun with --resume-batch %s if interrupted)", batch_id, batch_id
        ),
    )
    by_custom_id = {str(pid): pid for pid in to_describe}
    described = dict(fallback)
    failed = 0
    for result in results:
        pid = by_custom_id.get(result.custom_id)
        if pid is None:
            continue
        try:
            text = json.loads(result.content or "")["description"].strip()
        except (ValueError, KeyError, TypeError):
            failed += 1
            continue
        if text:
            described[pid] = text
    if failed:
        logger.warning("%d descriptions fell back to the raw listing text", failed)
    return described, sum(r.cost_usd for r in results)


if __name__ == "__main__":
    main()
