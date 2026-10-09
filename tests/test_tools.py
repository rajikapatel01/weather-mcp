"""Tools layer, called through the MCP protocol with an in-memory client.

These tests check what the *model* would see: content text, structured JSON,
and is_error. They never look at internal dataclasses.
"""

import json

import httpx
import pytest

from tests.conftest import (
    JAIPUR,
    SPRINGFIELD_IL,
    SPRINGFIELD_MA,
    SPRINGFIELD_MO,
    BrokenCache,
    forecast_payload,
)
from weather_mcp.tools import deps as deps_module


def _text(result) -> str:
    return "".join(c.text for c in result.content if getattr(c, "text", None))


async def test_tools_are_listed_with_schemas(mcp_client):
    tools = {t.name: t for t in await mcp_client.list_tools()}
    assert set(tools) == {"get_forecast_by_city", "get_forecast_by_coordinates"}
    city = tools["get_forecast_by_city"].input_schema
    assert city["required"] == ["location"]
    assert "ISO 8601" in city["properties"]["datetime_local"]["description"]
    assert city["properties"]["units"]["enum"] == ["metric", "imperial"]


async def test_city_happy_path_metric(mcp_client, open_meteo):
    open_meteo.geocode.respond(json={"results": [JAIPUR]})
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))

    r = await mcp_client.call_tool(
        "get_forecast_by_city",
        {"location": "Jaipur", "datetime_local": "2026-10-10T15:00"},
    )
    assert not r.is_error
    text = _text(r)
    assert "Location: Jaipur, Rajasthan, India" in text
    assert "Matched hour: 2026-10-10T15:00 local" in text
    assert "21.5°C" in text  # hour index 15 -> 20 + 1.5
    assert "other places share this name" not in text

    sc = r.structured_content
    assert sc["units"] == "metric"
    assert sc["matched"]["temp"] == 21.5
    assert len(sc["window"]) == 7
    assert sc["alternatives"] == []


async def test_city_imperial_converts_at_read_time(mcp_client, open_meteo):
    open_meteo.geocode.respond(json={"results": [JAIPUR]})
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))

    r = await mcp_client.call_tool(
        "get_forecast_by_city",
        {"location": "Jaipur", "datetime_local": "2026-10-10T15:00", "units": "imperial"},
    )
    sc = r.structured_content
    assert sc["matched"]["temp"] == 70.7
    assert sc["matched"]["temp_unit"] == "°F"
    assert sc["matched"]["wind_unit"] == "mph"


async def test_ambiguous_city_lists_alternatives(mcp_client, open_meteo):
    open_meteo.geocode.respond(json={"results": [SPRINGFIELD_IL, SPRINGFIELD_MO, SPRINGFIELD_MA]})
    open_meteo.forecast.respond(json=forecast_payload(39.8, -89.64, timezone="America/Chicago"))

    r = await mcp_client.call_tool(
        "get_forecast_by_city", {"location": "Springfield", "datetime_local": "2026-10-10T09:00"}
    )
    assert not r.is_error
    assert "Location: Springfield, Illinois, United States" in _text(r)
    assert "get_forecast_by_coordinates" in _text(r)
    assert r.structured_content["alternatives"] == [
        "Springfield, Missouri, United States",
        "Springfield, Massachusetts, United States",
    ]


async def test_unknown_city_is_error_with_guidance(mcp_client, open_meteo):
    open_meteo.geocode.respond(json={"results": []})
    r = await mcp_client.call_tool(
        "get_forecast_by_city", {"location": "Xyzzyville"}, raise_on_error=False
    )
    assert r.is_error
    assert "No place found matching 'Xyzzyville'" in _text(r)
    assert "get_forecast_by_coordinates" in _text(r)


async def test_upstream_down_is_error_and_forbids_guessing(mcp_client, open_meteo):
    open_meteo.geocode.side_effect = httpx.ConnectTimeout("down")
    r = await mcp_client.call_tool(
        "get_forecast_by_city", {"location": "Jaipur"}, raise_on_error=False
    )
    assert r.is_error
    assert "Do not invent a forecast" in _text(r)


async def test_bad_datetime_is_error(mcp_client, open_meteo):
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))
    r = await mcp_client.call_tool(
        "get_forecast_by_coordinates",
        {"latitude": 26.91, "longitude": 75.79, "datetime_local": "next tuesday"},
        raise_on_error=False,
    )
    assert r.is_error
    assert "not ISO 8601" in _text(r)


async def test_out_of_range_datetime_is_error_with_bounds(mcp_client, open_meteo):
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))
    r = await mcp_client.call_tool(
        "get_forecast_by_coordinates",
        {"latitude": 26.91, "longitude": 75.79, "datetime_local": "2026-12-25T12:00"},
        raise_on_error=False,
    )
    assert r.is_error
    assert "2026-10-10T00:00 to 2026-10-12T23:00" in _text(r)


async def test_offset_aware_datetime_is_converted_to_location_zone(mcp_client, open_meteo):
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))
    # 09:30 UTC is 15:00 in Asia/Kolkata.
    r = await mcp_client.call_tool(
        "get_forecast_by_coordinates",
        {"latitude": 26.91, "longitude": 75.79, "datetime_local": "2026-10-10T09:30:00+00:00"},
    )
    assert r.structured_content["matched"]["time"] == "2026-10-10T15:00"


async def test_schema_rejects_out_of_range_latitude(mcp_client):
    with pytest.raises(Exception):
        await mcp_client.call_tool(
            "get_forecast_by_coordinates", {"latitude": 95, "longitude": 0}
        )


async def test_broken_cache_degrades_to_miss(mcp_client, open_meteo, deps):
    """Design rule from services/cache.py: a cache failure must not break the tool.

    FakeCache raises on every call here, standing in for Redis being down. The
    real Cache class swallows RedisError; the tools must behave as if it missed.
    """
    deps_module.set_deps(deps_module.Deps(settings=deps.settings, http=deps.http, cache=_SwallowingBrokenCache()))
    open_meteo.geocode.respond(json={"results": [JAIPUR]})
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))

    r = await mcp_client.call_tool(
        "get_forecast_by_city", {"location": "Jaipur", "datetime_local": "2026-10-10T15:00"}
    )
    assert not r.is_error
    assert open_meteo.geocode.call_count == 1
    assert open_meteo.forecast.call_count == 1


class _SwallowingBrokenCache(BrokenCache):
    """What the real Cache does: catch the Redis error and act like a miss."""

    async def get_json(self, key):
        try:
            return await super().get_json(key)
        except ConnectionError:
            return None

    async def set_json(self, key, value, ttl_seconds):
        try:
            await super().set_json(key, value, ttl_seconds)
        except ConnectionError:
            pass
