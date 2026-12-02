"""Every environment variable Waypoint reads, validated in one place.

Values come from the process environment first, then from `.env` at the repo root. Nothing else in
the codebase reads `os.environ`. A missing required value or a malformed one raises at startup, not
at first use.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        # `KEY=` in .env means "not set", so optional keys fall back to their default and required
        # keys fail validation instead of silently becoming "".
        env_ignore_empty=True,
        # .env also carries VITE_* values meant for the frontend build.
        extra="ignore",
    )

    # --- core ---
    env: Literal["local", "ci", "prod"] = "local"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    database_url: str

    # --- LLM (decision 5: Anthropic models through OpenRouter) ---
    llm_provider: Literal["openrouter"] = "openrouter"
    openrouter_api_key: SecretStr
    llm_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_provider_only: str | None = None
    llm_model_primary: str = "anthropic/claude-opus-5"
    llm_model_cheap: str = "anthropic/claude-haiku-4.5"
    llm_max_retries: int = Field(default=3, ge=0)
    llm_timeout_seconds: float = Field(default=60, gt=0)
    llm_monthly_budget_usd: float = Field(default=100, ge=0)
    llm_trip_budget_usd: float = Field(default=1, gt=0)
    # A multi-city trip's cap instead (decision 13): this much per leg, plus the trip's own
    # calls (parsing, suggestions, the explanation). A one-city trip keeps the cap above.
    llm_leg_budget_usd: float = Field(default=0.6, gt=0)
    llm_trip_overhead_usd: float = Field(default=0.3, ge=0)

    # --- embeddings (decision 2) ---
    embedding_provider: Literal["local", "voyage", "openai"] = "local"
    embedding_model: str = "BAAI/bge-base-en-v1.5"
    embedding_dim: int = Field(default=768, gt=0)
    embedding_query_prefix: str = "Represent this sentence for searching relevant passages:"
    embedding_cache_enabled: bool = True

    # --- verification (Phase 8) ---
    verification_enabled: bool = True
    verification_provider: Literal["places", "web", "noop"] = "web"
    google_places_api_key: SecretStr | None = None
    web_search_provider: Literal["tavily", "brave", "exa"] = "tavily"
    tavily_api_key: SecretStr | None = None
    brave_api_key: SecretStr | None = None
    verify_concurrency: int = Field(default=5, gt=0)
    verify_timeout_seconds: float = Field(default=5, gt=0)
    verify_cache_ttl_seconds: int = Field(default=14400, ge=0)
    verify_retention_days: int = Field(default=30, gt=0)
    # Per trip: at most this many stops are checked (each web check is a search plus up to three
    # cheap-model reads), and one round of checks waits at most this long before solving.
    verify_max_places: int = Field(default=20, ge=0)
    # A place with no hours that a lookup found nothing for isn't looked up again for this long.
    hours_lookup_retry_days: int = Field(default=30, ge=0)
    # At most this many places with no hours are looked up per trip (named places first); the
    # rest get typical hours, flagged.
    hours_lookup_max_places: int = Field(default=3, ge=0)
    verify_deadline_seconds: float = Field(default=30, gt=0)
    # The request header the hosting edge puts the visitor's country in (e.g. CF-IPCountry,
    # CloudFront-Viewer-Country). Unset: not behind such an edge, so the header isn't trusted.
    edge_country_header: str | None = None
    # --- on-demand cities (decision 8) ---
    on_demand_overpass_timeout_seconds: int = Field(default=120, gt=0)
    # Longest a trip waits for a build. A live Lisbon fetch (5,553 places) took 400 s on public
    # Overpass, before loading and embedding.
    on_demand_build_seconds: float = Field(default=900, gt=0)
    # When the public Overpass servers fail a build, have the builder build the city from
    # its region's Geofabrik extract instead (backend/jobs/geofabrik_fallback.py).
    geofabrik_fallback: bool = True
    overpass_retry_seconds: float = Field(default=20, ge=0)  # pause before retrying busy servers
    # A URL or email added to the User-Agent of on-demand builds. Nominatim and Wikimedia ask
    # clients to give one, and Wikimedia rate-limits anonymous clients harder. Empty: none.
    api_contact: str = ""
    # Map tiles from CARTO are free up to 1M requests a month (commercial use); maps stop using its
    # basemap once browsers have reported this many in the calendar month (backend/api/map.py).
    map_tile_monthly_limit: int = Field(default=980_000, ge=0)
    # Dev portal sign-in (decision 12). COOKIE_SECURE must be on once served over HTTPS (hosted):
    # browsers then send the session cookie only over HTTPS. Sessions last SESSION_HOURS.
    cookie_secure: bool = False
    session_hours: int = Field(default=12, gt=0, le=24 * 30)
    # City builds running at once in the builder service (compose reads the same BUILD_CONCURRENCY).
    build_concurrency: int = Field(default=4, gt=0, le=32)
    # Public Overpass servers, tried in order when one is busy
    # (https://wiki.openstreetmap.org/wiki/Overpass_API#Public_Overpass_API_instances).
    overpass_urls: list[str] = [
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
        "https://overpass.private.coffee/api/interpreter",
    ]
    # --- exchange rates (decision 9) ---
    fx_url: str = "https://open.er-api.com/v6/latest/USD"
    fx_timeout_seconds: float = Field(default=10, gt=0)
    fx_refresh_hours: float = Field(default=24, gt=0)  # the source updates once a day
    fx_max_age_days: int = Field(default=7, ge=0)  # older stored rates aren't used
    circuit_breaker_threshold: int = Field(default=3, gt=0)
    circuit_breaker_reset_seconds: int = Field(default=60, gt=0)

    # --- OSRM ---
    osrm_url: str = "http://osrm:5000"
    # The walking graph OSRM_URL serves (an extract's name, as docker/osrm/prepare.sh built it).
    # Places are only routed by the router for their city's graph (cities.routing_graph): OSRM
    # snaps any coordinate to its own roads, so the wrong graph gives wrong times, not an error.
    osrm_graph: str | None = None
    # More routers, for cities in other regions: {"graph name": "base URL"}, as JSON in .env.
    osrm_routers: dict[str, str] = {}
    # The router service (docker/router): builds and serves a graph for every region. Compose sets
    # it; unset, only the routers above are used.
    router_service_url: str | None = None
    # The transit service (docker/transit): MOTIS over each city's open timetables, for public
    # transport on long walks. Compose sets it; unset, long walks offer only a taxi.
    transit_service_url: str | None = None
    osrm_profile: Literal["foot", "bicycle", "car"] = "foot"
    osrm_max_table_size: int = Field(default=1000, gt=0)
    # Per request. A slower answer counts as a failure for the breaker; the plan then uses
    # estimated walking times instead.
    osrm_timeout_seconds: float = Field(default=20, gt=0)

    # --- solver ---
    solver_time_limit_seconds: float = Field(default=10, gt=0)
    stay_area_tier2_enabled: bool = True
    stay_area_tier2_max_hotels: int = Field(default=10, gt=0)
    stay_area_tier2_budget_seconds: float = Field(default=30, gt=0)

    # --- harness caps ---
    agent_max_iterations: int = Field(default=12, gt=0)
    # Gather places with the agent loop (the primary model choosing searches), or with the
    # deterministic retrieval, one search per interest plus food and lodging (decision 13,
    # finding 1: the loop is the largest cost and mostly follows that recipe). Travelers choose
    # per trip (trips.use_agent, standard by default); this is only for callers that don't say:
    # the command line, tests, and the evaluation's "waypoint" arm.
    planner_use_agent: bool = True
    agent_wall_clock_seconds: float = Field(default=90, gt=0)

    # --- jobs (Phase 7) ---
    job_timeout_seconds: float = Field(default=300, gt=0)
    # Kept back from the agent loop for the solve and the explanation, so a slow agent can't
    # run the job out of time (the harness's per-stage time budget).
    stage_reserve_seconds: float = Field(default=60, gt=0)

    # --- affiliates (Phase 9) ---
    stay22_aid: str | None = None
    viator_partner_id: str | None = None
    getyourguide_partner_id: str | None = None

    # --- observability (optional) ---
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://cloud.langfuse.com"


@lru_cache
def get_settings() -> Settings:
    """The process-wide settings, loaded and validated once."""
    return Settings()
