"""server.py wiring: health is open, MCP is gated, OAuth discovery is advertised.

This is the only test that imports server.py. It runs with dummy Google
credentials and never completes a sign-in; it checks the *shape* of the
unauthenticated surface that Claude Desktop sees first.
"""

import importlib
from contextlib import asynccontextmanager

import httpx
import pytest

from weather_mcp.config import get_settings


@pytest.fixture
def server_module(monkeypatch):
    """Import server.py under dummy credentials and a fake base URL."""
    monkeypatch.setenv("OAUTH_CLIENT_ID", "test.apps.googleusercontent.com")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "test-secret-not-real")
    monkeypatch.setenv("JWT_SIGNING_KEY", "a-stable-test-signing-key-of-adequate-length")
    monkeypatch.setenv("BASE_URL", "https://weather.example.test")
    monkeypatch.setenv("REDIS_URL", "redis://unused:6379/0")  # never connected to
    get_settings.cache_clear()
    import weather_mcp.server as server
    yield importlib.reload(server)  # rebuild with the env above
    get_settings.cache_clear()


@asynccontextmanager
async def running(server_module):
    """Enter the ASGI lifespan and hand back an HTTP client bound to it.

    This must be used *inside* a test, not in a fixture: the lifespan opens an
    anyio task group, and anyio requires it to be closed by the same task that
    opened it. pytest-asyncio tears fixtures down in a different task.
    """
    asgi = server_module.mcp.http_app(stateless_http=True)
    async with asgi.router.lifespan_context(asgi):
        transport = httpx.ASGITransport(app=asgi)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://weather.example.test"
        ) as client:
            yield client


async def test_health_is_open_and_cheap(server_module):
    async with running(server_module) as app:
        r = await app.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "weather-mcp"}


async def test_mcp_endpoint_requires_bearer_token(server_module):
    async with running(server_module) as app:
        r = await app.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"accept": "application/json, text/event-stream"},
        )
    assert r.status_code == 401
    www = r.headers["www-authenticate"]
    assert www.startswith("Bearer")
    assert "resource_metadata=" in www


async def test_oauth_discovery_points_at_our_base_url(server_module):
    async with running(server_module) as app:
        pr = (await app.get("/.well-known/oauth-protected-resource/mcp")).json()
        asm = (await app.get("/.well-known/oauth-authorization-server")).json()
    assert pr["resource"] == "https://weather.example.test/mcp"
    assert pr["authorization_servers"] == ["https://weather.example.test/"]
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        assert asm[key].startswith("https://weather.example.test/")
