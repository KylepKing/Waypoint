"""The dev portal's costs (decision 12, part 3), admins only.

    GET /admin/costs

Two kinds of numbers, labeled apart:

- **Recorded by Waypoint**, this week (from Monday), month and year, in UTC: trips' model calls
  (llm_calls, split into planning and live checks) and everything else paid (spend_log: evaluation
  runs, description rewrites in builds).
- **Live from each service**, fetched by the server so no key reaches the browser: OpenRouter's key
  (spend today, this week, this month, in total; its limit and what's left) and Tavily's (plan
  credits used this month, pay-as-you-go use). Cached for a minute. A service that can't be reached
  is shown as unavailable, never as zero.

The two can differ: spend made before Waypoint recorded it (or from tools outside it) shows only in
the service's own figure.
"""

import time as clock
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import SignedIn, require_admin
from backend.config import get_settings
from backend.db.session import get_session

router = APIRouter(prefix="/admin")
Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[SignedIn, Depends(require_admin)]

CACHE_SECONDS = 60
_cache: dict[str, tuple[float, Any]] = {}


class Period(BaseModel):
    total_usd: float
    by_purpose: dict[str, float]  # planning, live checks, evaluation, builds


class OpenRouterLive(BaseModel):
    available: bool
    problem: str | None = None
    today_usd: float | None = None
    week_usd: float | None = None
    month_usd: float | None = None
    total_usd: float | None = None
    limit_usd: float | None = None
    remaining_usd: float | None = None


class TavilyLive(BaseModel):
    available: bool
    problem: str | None = None
    plan: str | None = None
    credits_used: int | None = None  # this billing month
    credits_limit: int | None = None
    paygo_used_usd: float | None = None
    paygo_limit_usd: float | None = None


class MapTiles(BaseModel):
    requests_this_month: int
    limit: int


class Costs(BaseModel):
    recorded: dict[str, Period]  # week | month | year
    openrouter: OpenRouterLive
    tavily: TavilyLive
    map_tiles: MapTiles


@router.get("/costs")
async def costs(_: Admin, session: Session) -> Costs:
    now = datetime.now(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    starts = {
        "week": day - timedelta(days=day.weekday()),
        "month": day.replace(day=1),
        "year": day.replace(month=1, day=1),
    }
    recorded = {name: await _period(session, start) for name, start in starts.items()}
    tiles = await session.scalar(
        text("SELECT requests FROM map_usage WHERE provider = 'carto' AND month = :m"),
        {"m": day.replace(day=1).date()},
    )
    return Costs(
        recorded=recorded,
        openrouter=await _cached("openrouter", _openrouter),
        tavily=await _cached("tavily", _tavily),
        map_tiles=MapTiles(
            requests_this_month=tiles or 0, limit=get_settings().map_tile_monthly_limit
        ),
    )


async def _period(session: AsyncSession, since: datetime) -> Period:
    rows = (
        await session.execute(
            text(
                "SELECT CASE WHEN purpose = 'extract' THEN 'live checks' ELSE 'planning' END,"
                " sum(cost_usd) FROM llm_calls WHERE created_at >= :since GROUP BY 1"
                " UNION ALL"
                " SELECT CASE purpose WHEN 'build' THEN 'builds' ELSE purpose END, sum(cost_usd)"
                " FROM spend_log WHERE at >= :since GROUP BY 1"
            ),
            {"since": since},
        )
    ).all()
    by_purpose: dict[str, float] = {}
    for purpose, cost in rows:
        by_purpose[purpose] = round(by_purpose.get(purpose, 0.0) + float(cost or 0), 4)
    return Period(total_usd=round(sum(by_purpose.values()), 4), by_purpose=by_purpose)


async def _cached(name: str, fetch: Any) -> Any:
    hit = _cache.get(name)
    if hit is not None and clock.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    value = await fetch()
    _cache[name] = (clock.monotonic(), value)
    return value


async def _openrouter() -> OpenRouterLive:
    key = get_settings().openrouter_api_key.get_secret_value()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}
            )
            response.raise_for_status()
            data = response.json()["data"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return OpenRouterLive(available=False, problem=type(exc).__name__)
    return OpenRouterLive(
        available=True,
        today_usd=data.get("usage_daily"),
        week_usd=data.get("usage_weekly"),
        month_usd=data.get("usage_monthly"),
        total_usd=data.get("usage"),
        limit_usd=data.get("limit"),
        remaining_usd=data.get("limit_remaining"),
    )


async def _tavily() -> TavilyLive:
    key = get_settings().tavily_api_key
    if key is None:
        return TavilyLive(available=False, problem="no Tavily key configured")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                "https://api.tavily.com/usage",
                headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            )
            response.raise_for_status()
            account = response.json()["account"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return TavilyLive(available=False, problem=type(exc).__name__)
    return TavilyLive(
        available=True,
        plan=account.get("current_plan"),
        credits_used=account.get("plan_usage"),
        credits_limit=account.get("plan_limit"),
        paygo_used_usd=account.get("paygo_usage"),
        paygo_limit_usd=account.get("paygo_limit"),
    )
