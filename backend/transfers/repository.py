"""Transfer estimates kept as research (decision 11): every estimate goes into transfer_estimates
with its source and expiry, so the next trip between the same two cities reads it back.

City keys are a built city's slug or "geonames:<id>". The table keeps no clock times: a cached
estimate comes back leaving at its mode's default time; `estimate.at` re-times it. The caller
commits.
"""

from datetime import timedelta
from typing import Any, cast

import psycopg

from backend.transfers.estimate import Mode, TransferEstimate, at, default_depart


def cached(
    conn: psycopg.Connection[Any], origin_key: str, dest_key: str
) -> TransferEstimate | None:
    """The newest unexpired estimate from origin to destination, any mode, or None."""
    row = conn.execute(
        "SELECT mode, distance_km, minutes, price_usd, source FROM transfer_estimates"
        " WHERE origin = %s AND destination = %s AND expires_at > now()"
        " ORDER BY confirmed_at DESC LIMIT 1",
        (origin_key, dest_key),
    ).fetchone()
    if row is None:
        return None
    mode = cast(Mode, row[0])
    leave = default_depart(mode)
    plain = TransferEstimate(mode, float(row[1]), int(row[2]), row[3], leave, leave, str(row[4]))
    return at(plain, leave)


def save(
    conn: psycopg.Connection[Any],
    origin_key: str,
    dest_key: str,
    est: TransferEstimate,
    days: int = 90,
) -> None:
    """Keep `est` for `days`, replacing any earlier estimate for the same pair and mode."""
    conn.execute(
        "INSERT INTO transfer_estimates"
        " (origin, destination, mode, minutes, distance_km, price_usd, source, confirmed_at,"
        " expires_at)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now() + %s)"
        " ON CONFLICT (origin, destination, mode) DO UPDATE SET minutes = EXCLUDED.minutes,"
        " distance_km = EXCLUDED.distance_km, price_usd = EXCLUDED.price_usd,"
        " source = EXCLUDED.source, confirmed_at = EXCLUDED.confirmed_at,"
        " expires_at = EXCLUDED.expires_at",
        (
            origin_key,
            dest_key,
            est.mode,
            est.minutes,
            est.distance_km,
            est.price_usd,
            est.source,
            timedelta(days=days),
        ),
    )
