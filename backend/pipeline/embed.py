"""Embed every place in a city with the local bge model (decision 2).

    python -m backend.pipeline.embed new-orleans

Documents are embedded with *no* prefix; retrieval adds EMBEDDING_QUERY_PREFIX to queries only
(Phase 5, retrieval/queries.py). Each row records the model that produced it, so a future model
change can be backfilled incrementally. The model (~440MB) downloads on first run into the
worker's hf-cache volume.
"""

import argparse
import logging

import psycopg
from pgvector.psycopg import register_vector
from sentence_transformers import SentenceTransformer

from backend.config import get_settings
from backend.db.session import sync_database_url
from backend.pipeline.cities import CITIES

logger = logging.getLogger(__name__)


def document_text(name: str, category: str, description: str | None) -> str:
    return f"{name}. {category}. {description or ''}".strip()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("city", choices=sorted(CITIES))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the model download is chatty
    settings = get_settings()

    model = SentenceTransformer(settings.embedding_model, device="cpu")
    dim = model.get_embedding_dimension()
    if dim != settings.embedding_dim:
        raise SystemExit(
            f"{settings.embedding_model} gives {dim} dims, schema expects {settings.embedding_dim}"
        )

    with psycopg.connect(sync_database_url()) as conn:
        register_vector(conn)
        rows = conn.execute(
            "SELECT p.id, p.name, p.category, p.description FROM places p"
            " JOIN cities c ON c.id = p.city_id WHERE c.slug = %s ORDER BY p.id",
            (args.city,),
        ).fetchall()
        if not rows:
            raise SystemExit(f"no places for {args.city}; run ingest_osm first")
        texts = [
            document_text(name, category, description) for _, name, category, description in rows
        ]
        vectors = model.encode(
            texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False
        )
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE places SET embedding = %s, embedding_model = %s, embedded_at = now()"
                " WHERE id = %s",
                [
                    (vector, settings.embedding_model, row[0])
                    for row, vector in zip(rows, vectors, strict=True)
                ],
            )
    logger.info("embedded %d places with %s", len(rows), settings.embedding_model)


if __name__ == "__main__":
    main()
