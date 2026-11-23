"""FastAPI app and routes."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api import auth, builds, costs, map, ops, places, portal, trips
from backend.api.schemas import HealthResponse
from backend.config import get_settings
from backend.db.session import get_engine, get_session, schema_revision
from backend.jobs.app import defer_app as jobs

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Load settings before serving anything, so a bad .env stops the process at boot.
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    async with jobs.open_async():  # the job queue's connection pool, for deferring trips
        yield
    await get_engine().dispose()


app = FastAPI(title="Waypoint", lifespan=lifespan)
app.include_router(trips.router)
app.include_router(places.router)
app.include_router(map.router)
app.include_router(auth.router)
app.include_router(portal.router)
app.include_router(costs.router)
app.include_router(builds.router)
app.include_router(ops.router)


@app.get("/health", response_model=HealthResponse)
async def health(
    response: Response, session: Annotated[AsyncSession, Depends(get_session)]
) -> HealthResponse:
    """200 only when the database is reachable and migrated; 503 otherwise."""
    try:
        revision = await schema_revision(session)
    except (SQLAlchemyError, OSError):
        logger.exception("health check could not reach the database")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="unavailable", database="unreachable")

    if revision is None:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="unavailable", database="not_migrated")

    return HealthResponse(status="ok", database="ok", schema_revision=revision)
