"""An internal monthly cap on paid-per-request map tiles (CARTO), below the free allowance.

Browsers fetch tiles straight from the provider, so the server never sees them: each map counts
the requests it sends there and reports them here in batches (POST /map/usage), and asks before
drawing whether the month still has room (GET /map/allowance). Months are calendar months in UTC,
as CARTO counts them. Once the count reaches MAP_TILE_MONTHLY_LIMIT, maps draw without a basemap
until the next month.

It errs on the safe side: tiles a browser serves from its cache are counted too, so the count runs
high, never low. A report is capped (MAX_REPORT) so one client can't push the count far; the worst a
bad client can do is stop the basemap early, never run up a bill.
"""

from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.session import get_session

router = APIRouter()
Session = Annotated[AsyncSession, Depends(get_session)]

Provider = Literal["carto"]
MAX_REPORT = 2000  # requests one report may add: a map view is a few dozen to a few hundred


class MapAllowance(BaseModel):
    provider: Provider
    month: date  # the first day of the counted month (UTC)
    used: int
    limit: int
    allowed: bool  # False: draw the map without the provider's basemap


class MapUsage(BaseModel):
    provider: Provider
    requests: int = Field(ge=1, le=MAX_REPORT)


def this_month() -> date:
    return datetime.now(UTC).date().replace(day=1)


@router.get("/map/allowance")
async def map_allowance(session: Session, provider: Provider = "carto") -> MapAllowance:
    month = this_month()
    used = await session.scalar(
        text("SELECT requests FROM map_usage WHERE provider = :provider AND month = :month"),
        {"provider": provider, "month": month},
    )
    limit = get_settings().map_tile_monthly_limit
    return MapAllowance(
        provider=provider, month=month, used=used or 0, limit=limit, allowed=(used or 0) < limit
    )


@router.post("/map/usage", status_code=status.HTTP_204_NO_CONTENT)
async def map_usage(body: MapUsage, session: Session) -> Response:
    await session.execute(
        text(
            "INSERT INTO map_usage (provider, month, requests) VALUES (:provider, :month, :n)"
            " ON CONFLICT (provider, month) DO UPDATE"
            " SET requests = map_usage.requests + EXCLUDED.requests"
        ),
        {"provider": body.provider, "month": this_month(), "n": body.requests},
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
