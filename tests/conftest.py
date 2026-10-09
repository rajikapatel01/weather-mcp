"""Shared test fixtures.

Three rules shape these tests:
  1. No network. Open-Meteo is replaced by respx routes that return canned JSON.
  2. No Redis. Cache is replaced by an in-memory dict with the same interface.
  3. No OAuth. Tool tests build a bare FastMCP with just our two tools, so the
     protocol path (schema -> validation -> ToolResult) is exercised without
     Google in the loop. server.py wiring is tested separately in test_server.py.
"""

from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client, FastMCP

from weather_mcp.config import Settings
from weather_mcp.services.forecast import FORECAST_URL, HOURLY_FIELDS
from weather_mcp.services.geocoder import GEOCODE_URL
from weather_mcp.tools import deps as deps_module
from weather_mcp.tools.forecast_tools import get_forecast_by_city, get_forecast_by_coordinates


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #

class FakeCache:
    """Same two methods as services.cache.Cache, backed by a dict.

    Records every call so tests can assert "this was a cache hit" or
    "this wrote one entry" without inspecting Redis.
    """

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.gets: list[str] = []
        self.sets: list[tuple[str, int]] = []

    async def get_json(self, key: str) -> Any | None:
        self.gets.append(key)
        return self.store.get(key)

    async def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        self.sets.append((key, ttl_seconds))
        self.store[key] = value

    async def close(self) -> None:
        pass


class BrokenCache(FakeCache):
    """Simulates Redis being down: every call raises."""

    async def get_json(self, key: str) -> Any | None:
        raise ConnectionError("redis down")

    async def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        raise ConnectionError("redis down")


# --------------------------------------------------------------------------- #
# Canned Open-Meteo responses
# --------------------------------------------------------------------------- #

JAIPUR = {
    "name": "Jaipur", "country": "India", "admin1": "Rajasthan",
    "latitude": 26.9124, "longitude": 75.7873, "timezone": "Asia/Kolkata", "population": 3073350,
}
SPRINGFIELD_IL = {
    "name": "Springfield", "country": "United States", "admin1": "Illinois",
    "latitude": 39.8017, "longitude": -89.6437, "timezone": "America/Chicago", "population": 114394,
}
SPRINGFIELD_MO = {
    "name": "Springfield", "country": "United States", "admin1": "Missouri",
    "latitude": 37.2153, "longitude": -93.2982, "timezone": "America/Chicago", "population": 169176,
}
SPRINGFIELD_MA = {
    "name": "Springfield", "country": "United States", "admin1": "Massachusetts",
    "latitude": 42.1015, "longitude": -72.5898, "timezone": "America/New_York", "population": 155929,
}

# A fixed anchor so tests are deterministic. The forecast runs 3 days from here.
ANCHOR = datetime(2026, 10, 10, 0, 0)
FORECAST_HOURS = 72


def forecast_payload(
    lat: float, lon: float, timezone: str = "Asia/Kolkata", start: datetime = ANCHOR,
    hours: int = FORECAST_HOURS,
) -> dict:
    """Build an Open-Meteo-shaped hourly payload with recognisable values.

    temperature = 20 + hour_index * 0.1 so each hour is distinct and a test can
    check that the right hour was selected just by looking at the temperature.
    """
    times = [(start + timedelta(hours=i)).isoformat(timespec="minutes") for i in range(hours)]
    hourly: dict[str, list] = {"time": times}
    for field in HOURLY_FIELDS:
        hourly[field] = []
    for i in range(hours):
        hourly["temperature_2m"].append(round(20 + i * 0.1, 1))
        hourly["apparent_temperature"].append(round(19 + i * 0.1, 1))
        hourly["relative_humidity_2m"].append(50)
        hourly["precipitation_probability"].append(i % 100)
        hourly["precipitation"].append(0.0)
        hourly["weather_code"].append(1)
        hourly["wind_speed_10m"].append(10.0)
        hourly["wind_direction_10m"].append(180)
    return {"latitude": lat, "longitude": lon, "timezone": timezone, "hourly": hourly}


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #

@pytest.fixture
def fake_cache() -> FakeCache:
    return FakeCache()


@pytest.fixture
def settings() -> Settings:
    # Explicit values so a developer's .env cannot leak into the tests.
    return Settings(
        _env_file=None,
        redis_url="redis://unused",
        geocode_cache_ttl_seconds=100,
        forecast_cache_ttl_seconds=10,
        forecast_horizon_days=3,
        forecast_window_hours=3,
    )


@pytest.fixture
def open_meteo():
    """Mock the two Open-Meteo endpoints. Tests set the response they want."""
    with respx.mock(assert_all_called=False) as router:
        router.geocode = router.get(GEOCODE_URL)
        router.forecast = router.get(FORECAST_URL)
        yield router


@pytest.fixture
async def http() -> httpx.AsyncClient:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
async def deps(settings, http, fake_cache):
    """Install fake dependencies for the tools layer, then uninstall after."""
    d = deps_module.Deps(settings=settings, http=http, cache=fake_cache)
    deps_module.set_deps(d)
    yield d
    deps_module.set_deps(None)


@pytest.fixture
async def mcp_client(deps):
    """In-memory MCP client against a bare server holding only our two tools.

    No HTTP, no auth. Calls still go through the real protocol: argument
    validation against the generated schema, ToolResult serialisation, etc.
    """
    server = FastMCP("weather-test")
    server.tool(get_forecast_by_city)
    server.tool(get_forecast_by_coordinates)
    async with Client(server) as client:
        yield client
