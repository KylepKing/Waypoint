# One image per role, sharing a base. Compose picks the stage and the command.
#   app     api and migrate: main dependencies only
#   worker  offline pipeline CLIs (and, from Phase 7, the job worker): adds the pipeline group
#   dev     lint, type-check and test tooling; expects the repo bind-mounted at /app
FROM python:3.12-slim AS base

COPY --from=ghcr.io/astral-sh/uv:0.12.20 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./


FROM base AS dev
# libexpat: pyosmium's wheel links against it and slim images don't ship it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libexpat1 \
 && rm -rf /var/lib/apt/lists/*
RUN uv sync --frozen --no-install-project
ENV PYTHONPATH=/app
CMD ["bash"]


FROM base AS worker
RUN apt-get update \
 && apt-get install -y --no-install-recommends libexpat1 \
 && rm -rf /var/lib/apt/lists/*
RUN uv sync --frozen --no-default-groups --group pipeline --no-install-project
COPY alembic.ini ./
COPY alembic ./alembic
COPY backend ./backend
RUN uv sync --frozen --no-default-groups --group pipeline
# The cache dir exists before the hf-cache volume mounts there, so the volume is owned by waypoint.
RUN useradd --create-home --uid 1000 waypoint  && mkdir -p /home/waypoint/.cache/huggingface  && chown -R waypoint /home/waypoint/.cache
USER waypoint


FROM base AS app
# Dependencies first, in their own layer, so code edits don't reinstall them.
RUN uv sync --frozen --no-default-groups --no-install-project

COPY alembic.ini ./
COPY alembic ./alembic
COPY backend ./backend
RUN uv sync --frozen --no-default-groups

RUN useradd --create-home --uid 1000 waypoint
USER waypoint

EXPOSE 8000
CMD ["uvicorn", "backend.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
