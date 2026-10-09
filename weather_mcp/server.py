"""Composition root: wires config, auth, tools and HTTP routes into one app.

This is the only file that knows about *all* the layers. Everything below it
(services, tools) is importable and testable without an HTTP server or OAuth.

Run locally:   python -m weather_mcp.server
Run on Render: the Dockerfile calls the same entry point.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio.stores.redis import RedisStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from starlette.requests import Request
from starlette.responses import JSONResponse

from weather_mcp.config import Settings, get_settings
from weather_mcp.tools.deps import get_deps
from weather_mcp.tools.forecast_tools import (
    get_forecast_by_city,
    get_forecast_by_coordinates,
)

log = logging.getLogger(__name__)

# What the host shows the model about this server as a whole. Tool docstrings
# say what each tool does; this says when to reach for the server at all.
INSTRUCTIONS = """\
Live weather forecasts for any place on Earth, up to about 16 days ahead, from
Open-Meteo. Prefer get_forecast_by_city when the user names a place and
get_forecast_by_coordinates when they give latitude/longitude or when a city
name was ambiguous. Times are local to the location. Never invent weather:
if a tool returns an error, relay its guidance to the user.
"""


def build_auth(settings: Settings) -> GoogleProvider:
    """Google sign-in for every MCP client, with state that survives restarts.

    GoogleProvider is an OAuth *proxy*: the MCP client (Claude Desktop) does
    OAuth with *this server*, and this server does OAuth with Google. That means
    this server issues its own access tokens and must remember the clients that
    registered with it. Two things make that survive a Render restart:

    - client_storage in Redis instead of the default on-disk store. Render's
      free-tier disk is wiped on every deploy and spin-down.
    - a fixed jwt_signing_key. Tokens are signed with it; if it changed on
      restart every signed-in client would be silently invalid.

    Tokens in Redis are encrypted at rest with a key derived from the signing
    key, matching what fastmcp does for its own default store.
    """
    if not settings.oauth_client_id or not settings.oauth_client_secret:
        raise RuntimeError(
            "OAUTH_CLIENT_ID and OAUTH_CLIENT_SECRET must be set. "
            "This server never runs unauthenticated."
        )

    signing_key = settings.jwt_signing_key or settings.oauth_client_secret
    redis_store = RedisStore(url=settings.redis_url, default_collection="oauth")
    encrypted_store = FernetEncryptionWrapper(
        redis_store,
        source_material=signing_key,
        salt="weather-mcp-oauth-storage",
        raise_on_decryption_error=False,  # key rotation => re-register, not crash
    )

    return GoogleProvider(
        client_id=settings.oauth_client_id,
        client_secret=settings.oauth_client_secret,
        base_url=settings.base_url,  # must match the redirect URI registered with Google
        required_scopes=["openid", "https://www.googleapis.com/auth/userinfo.email"],
        client_storage=encrypted_store,
        jwt_signing_key=settings.jwt_signing_key or None,
    )


@asynccontextmanager
async def lifespan(server: FastMCP) -> AsyncIterator[None]:
    """Runs once at startup (before the yield) and once at shutdown (after).

    Startup: build the shared HTTP client and Redis connection now so the first
    real request does not pay for it. Shutdown: close them so Render's SIGTERM
    does not leave half-open sockets.
    """
    deps = get_deps()
    log.info("weather-mcp started; redis=%s", deps.settings.redis_url.split("@")[-1])
    try:
        yield
    finally:
        await deps.close()


def create_server() -> FastMCP:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    mcp = FastMCP(
        name="weather",
        instructions=INSTRUCTIONS,
        version="0.1.0",
        auth=build_auth(settings),
        lifespan=lifespan,
        # Pydantic validation errors are useful to the model; keep them readable.
        mask_error_details=False,
    )

    # Register the plain async functions from tools/ as MCP tools. The
    # schema the model sees is generated from their type hints + Field().
    mcp.tool(get_forecast_by_city)
    mcp.tool(get_forecast_by_coordinates)

    # Health endpoint for Render and the keep-alive cron. Custom routes sit
    # outside the MCP path, so they are NOT behind OAuth. Keep it boring:
    # no secrets, no upstream calls, no Redis round-trip.
    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "weather-mcp"})

    return mcp


# Module-level instance so `fastmcp run weather_mcp/server.py` and tests can import it.
mcp = create_server()


def main() -> None:
    settings = get_settings()
    mcp.run(
        transport="http",
        host="0.0.0.0",  # Render routes traffic to the container's external interface
        port=settings.port,
        # Stateless: every request carries everything needed; no server-side
        # session table. Lets Render restart or scale us without breaking clients.
        stateless_http=True,
        show_banner=False,
    )


if __name__ == "__main__":
    main()
