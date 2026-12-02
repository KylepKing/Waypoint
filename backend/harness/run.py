"""Plan a trip from a plain-English request, end to end, and print it (spec: Phase 6 done-when).

    python -m backend.harness.run "Two nights in New Orleans from Nov 12 for two, live jazz, $900"

Needs the database, the city loaded, and OSRM for walking times. Every model call is listed with
its tokens and cost at the end; --max-cost-usd (default $1) stops the trip from spending more.
"""

import argparse
import logging
import sys
from datetime import date

from backend.solvers.models import clock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("request", help="the trip, as a traveler would ask")
    parser.add_argument("--max-cost-usd", type=float, default=1.0)
    parser.add_argument("--today", type=date.fromisoformat, default=date.today())
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    import httpx
    import psycopg
    from timezonefinder import TimezoneFinder

    from backend import spend
    from backend.breaker import CircuitBreaker
    from backend.config import get_settings
    from backend.db.session import sync_database_url
    from backend.harness.cities import OnDemandCities
    from backend.harness.orchestrator import plan_request
    from backend.harness.verify import VerifyStage
    from backend.jobs.suggesting import suggester
    from backend.llm.gateway import Gateway
    from backend.pipeline.matrix import ensure_walking_times
    from backend.rates import current_rates, fetch_open_er_api
    from backend.retrieval.queries import local_embedder
    from backend.retrieval.repository import PlaceRepository
    from backend.verification.verifier import EvidenceCache

    llm = Gateway()
    settings = get_settings()
    embedder = local_embedder()
    zones = TimezoneFinder()
    with psycopg.connect(sync_database_url()) as conn:

        def ensure(ids: object) -> None:
            ensure_walking_times(conn, ids)  # type: ignore[arg-type]
            conn.commit()

        repo = PlaceRepository(conn, embedder)
        assert embedder.encode_documents is not None
        suggest = suggester(httpx.Client(timeout=20), embedder.embed, embedder.encode_documents)
        outcome = plan_request(
            args.request,
            llm,
            repo,
            ensure,
            today=args.today,
            max_cost_usd=args.max_cost_usd,
            verification=VerifyStage.from_settings(llm, breakers={}, cache=EvidenceCache()),
            rates=current_rates(conn, fetch_open_er_api, CircuitBreaker.from_settings()),
            cities=OnDemandCities(
                conn,
                httpx.Client(timeout=settings.on_demand_overpass_timeout_seconds + 30),
                embedder.encode_documents,
                settings.embedding_model,
                lambda lat, lon: zones.timezone_at(lat=lat, lng=lon),
                today=args.today,
            ),
            suggest=suggest(conn, llm),
            locate=repo.locate,
            month_left_usd=args.max_cost_usd,  # a multi-city trip's cap stays within it
        )
        # Not a stored trip, so its model calls aren't in llm_calls: the portal's costs record it.
        spend.record(
            conn,
            service="openrouter",
            purpose="planning",
            cost_usd=outcome.ledger.cost_usd,
            detail={"source": "command line", "request": args.request[:200]},
        )
        conn.commit()

    print(f"\nstatus: {outcome.status} ({outcome.mode})")
    if outcome.question:
        print(f"question for the traveler: {outcome.question}")
    if outcome.result is not None:
        names = outcome.names
        print(f"hotel: {names.get(outcome.result.hotel_id or '', '-')}")
        if outcome.result.binding_constraint:
            print(f"binding constraint: {outcome.result.binding_constraint}")
        for day in outcome.result.days:
            print(f"\n{day.date:%a %b %d}  ({day.travel_minutes} min walking)")
            for s in day.stops:
                meal = f"  [{s.meal}]" if s.meal else ""
                check = outcome.checks.get(s.place_id)
                status = (
                    f"  ! {check.flag}"
                    if check and check.flag
                    else "  (verified)"
                    if check and check.verified
                    else ""
                )
                print(
                    f"  {clock(s.arrival):%H:%M}-{clock(s.departure):%H:%M}  "
                    f"{names.get(s.place_id, s.place_id)}{meal}{status}"
                )
                long = outcome.long_legs.get((day.date, s.place_id))
                if long is not None:
                    ways = [f"{long.mode}, {s.travel_minutes_from_previous} min planned"]
                    if long.transit is not None:
                        bus = long.transit
                        ways.append(
                            f"transit {bus.minutes} min ({bus.summary}, leave {bus.leave_at:%H:%M})"
                        )
                    if long.ride is not None:
                        ways.append(f"taxi {long.ride.minutes} min (${long.ride.price_usd})")
                    print(f"      getting there: {'; '.join(ways)}")
    if len(outcome.legs) > 1 or outcome.transfers:
        print("\nlegs:")
        for leg in outcome.legs:
            print(
                f"  {leg.sequence}. {leg.name} ({leg.city}) from {leg.start_date}, {leg.nights}"
                f" nights, {leg.mode}, budget {leg.budget}, fallbacks {leg.fallbacks}"
            )
        for t in outcome.transfers:
            e = t.estimate
            print(
                f"  {t.from_name} -> {t.to_name} {t.date}: {e.mode}"
                f" {e.depart:%H:%M}-{e.arrive:%H:%M}"
                f" ({e.minutes} min, {e.distance_km:.0f} km), {t.price} per traveler, estimated"
            )
    for sug in outcome.suggestions:
        travel = sug.travel
        how = "" if travel is None else f", {travel.mode} {travel.minutes} min from {sug.from_name}"
        print(f"  suggested: {sug.name} ({sug.nights} nights{how}): {sug.reasons}")
    if outcome.explanation:
        print(f"\n{outcome.explanation}")

    print("\nstages:")
    for stage, detail in outcome.events:
        print(f"  {stage}: {detail[:150]}")
    print("\nmodel calls:")
    for c in outcome.ledger.calls:
        print(
            f"  {c.purpose:<8} {c.prompt_tokens:>6} in ({c.cached_tokens:>5} cached) "
            f"{c.completion_tokens:>5} out  ${c.cost_usd:.4f}  {c.seconds:.1f}s"
        )
    print(f"  total: {len(outcome.ledger.calls)} calls, ${outcome.ledger.cost_usd:.4f}")
    return 0 if outcome.status in ("planned", "infeasible", "clarify", "suggest") else 1


if __name__ == "__main__":
    sys.exit(main())
