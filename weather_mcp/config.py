"""Runtime configuration, read once from environment variables at startup.

Nothing else in the codebase reads os.environ directly. Every layer that needs
a setting asks for `get_settings()`, so there is exactly one place to look when
a value is wrong in production.
"""

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Server ---
    port: int = Field(default=8000, description="Port to bind. Render injects PORT.")
    log_level: str = Field(default="INFO")
    base_url: str = Field(
        default="http://localhost:8000",
        # Render injects RENDER_EXTERNAL_URL with the service's public URL, so
        # the deploy does not need to know its own hostname ahead of time.
        # An explicit BASE_URL still wins, e.g. behind a custom domain.
        validation_alias=AliasChoices("BASE_URL", "RENDER_EXTERNAL_URL"),
        description="Public HTTPS URL of this server. Advertised in OAuth metadata.",
    )

    # --- Cache ---
    redis_url: str = Field(default="redis://localhost:6379/0")
    geocode_cache_ttl_seconds: int = Field(default=30 * 24 * 3600)  # 30 days
    forecast_cache_ttl_seconds: int = Field(default=15 * 60)  # 15 minutes

    # --- Upstream ---
    open_meteo_timeout_seconds: float = Field(default=10.0)
    forecast_horizon_days: int = Field(
        default=16, description="Open-Meteo's maximum forecast range."
    )
    forecast_window_hours: int = Field(
        default=3, description="Hours returned on each side of the requested hour."
    )

    # --- OAuth (identity provider app credentials) ---
    oauth_client_id: str = Field(default="")
    oauth_client_secret: str = Field(default="")
    jwt_signing_key: str = Field(
        default="",
        description=(
            "Secret used to sign the access tokens this server issues to MCP clients. "
            "Must be stable across restarts and at least 32 random characters. "
            "If empty, fastmcp derives one from oauth_client_secret."
        ),
    )


@lru_cache
def get_settings() -> Settings:
    """Build Settings once and reuse it for the life of the process."""
    return Settings()
