"""The two tools the LLM sees.

Everything the model knows about this server comes from the function names,
the docstrings, and the parameter descriptions below. Write them for the model.

Each tool returns a ToolResult with:
  - content: compact text the model reads
  - structured_content: the same facts as JSON for hosts that can use it
  - is_error=True with an actionable message when something goes wrong
"""

import logging
from datetime import datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastmcp.tools import ToolResult
from pydantic import Field

from weather_mcp.services.errors import (
    LocationNotFound,
    OutOfForecastRange,
    UpstreamUnavailable,
)
from weather_mcp.services.forecast import (
    Forecast,
    HourForecast,
    c_to_f,
    get_hourly_forecast,
    kmh_to_mph,
    select_window,
)
from weather_mcp.services.geocoder import Place, geocode
from weather_mcp.tools.deps import get_deps

log = logging.getLogger(__name__)

Units = Literal["metric", "imperial"]

# Parameter descriptions are shared by both tools so they never drift apart.
DatetimeParam = Annotated[
    str | None,
    Field(
        description=(
            "Local time AT THE LOCATION in ISO 8601, e.g. '2026-10-10T15:00'. "
            "Omit for the current weather. Forecasts cover roughly the next 16 days. "
            "If the user gives a relative time like 'tomorrow afternoon', convert it "
            "to an explicit local timestamp before calling."
        ),
    ),
]
UnitsParam = Annotated[
    Units,
    Field(description="'metric' (°C, km/h, mm) or 'imperial' (°F, mph, mm)."),
]


async def get_forecast_by_city(
    location: Annotated[
        str,
        Field(
            description=(
                "City or town name, optionally with region and country to disambiguate, "
                "e.g. 'Jaipur, India' or 'Springfield, Illinois'."
            ),
            min_length=1,
            max_length=120,
        ),
    ],
    datetime_local: DatetimeParam = None,
    units: UnitsParam = "metric",
) -> ToolResult:
    """Get the weather forecast for a named city or town at a given local time.

    Use this when the user names a place. The result states which place was
    matched (with country and coordinates); if the name was ambiguous, other
    candidates are listed and you should confirm with the user or call
    get_forecast_by_coordinates with the exact coordinates instead.
    """
    deps = get_deps()
    s = deps.settings
    try:
        candidates = await geocode(
            location, http=deps.http, cache=deps.cache,
            cache_ttl_seconds=s.geocode_cache_ttl_seconds,
        )
    except LocationNotFound:
        return _error(
            f"No place found matching '{location}'. Try adding the country, "
            f"check the spelling, or use get_forecast_by_coordinates."
        )
    except UpstreamUnavailable as exc:
        return _upstream_error(exc)

    place = candidates[0]
    alternatives = [p.label for p in candidates[1:4] if p.label != place.label]
    return await _forecast_for(
        place.latitude, place.longitude, place.label, datetime_local, units, alternatives
    )


async def get_forecast_by_coordinates(
    latitude: Annotated[float, Field(ge=-90, le=90, description="Decimal degrees, -90 to 90.")],
    longitude: Annotated[float, Field(ge=-180, le=180, description="Decimal degrees, -180 to 180.")],
    datetime_local: DatetimeParam = None,
    units: UnitsParam = "metric",
) -> ToolResult:
    """Get the weather forecast for exact coordinates at a given local time.

    Use this when the user gives latitude/longitude, when a city name was
    ambiguous, or for places that are not towns (a mountain, a lake, a route
    point). No geocoding is performed.
    """
    label = f"{latitude:.4f}, {longitude:.4f}"
    return await _forecast_for(latitude, longitude, label, datetime_local, units, [])


# --------------------------------------------------------------------------- #
# Shared implementation
# --------------------------------------------------------------------------- #

async def _forecast_for(
    lat: float, lon: float, label: str,
    datetime_local: str | None, units: Units, alternatives: list[str],
) -> ToolResult:
    deps = get_deps()
    s = deps.settings
    try:
        forecast = await get_hourly_forecast(
            lat, lon, http=deps.http, cache=deps.cache,
            cache_ttl_seconds=s.forecast_cache_ttl_seconds,
            forecast_days=s.forecast_horizon_days,
        )
    except UpstreamUnavailable as exc:
        return _upstream_error(exc)

    try:
        requested = _parse_local_datetime(datetime_local, forecast.timezone)
    except ValueError as exc:
        return _error(str(exc))

    try:
        matched, window = select_window(forecast, requested, window_hours=s.forecast_window_hours)
    except OutOfForecastRange as exc:
        return _error(
            f"Forecast for {label} is only available from {exc.earliest} to {exc.latest} "
            f"(local time). Requested {exc.requested} is outside that range. "
            f"Tell the user the forecast horizon is about 16 days; do not guess."
        )

    log.info("forecast ok place=%r matched=%s units=%s", label, matched.time, units)
    return ToolResult(
        content=_render_text(label, forecast, matched, window, units, alternatives),
        structured_content=_render_json(label, forecast, matched, window, units, alternatives),
    )


def _parse_local_datetime(value: str | None, tz_name: str) -> datetime | None:
    """ISO 8601 -> naive local datetime at the location. None means now."""
    if value is None or value.strip() == "":
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(
            f"datetime_local '{value}' is not ISO 8601. Use e.g. '2026-10-10T15:00' "
            f"(local time at the location)."
        )
    if dt.tzinfo is not None:
        # Caller supplied an offset: honour it by converting to the location's zone.
        dt = dt.astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)
    return dt


def _fmt_hour(h: HourForecast, units: Units) -> dict:
    if units == "imperial":
        return {
            "time": h.time, "temp": c_to_f(h.temperature_c), "feels_like": c_to_f(h.feels_like_c),
            "temp_unit": "°F", "wind": kmh_to_mph(h.wind_speed_kmh), "wind_unit": "mph",
            "humidity_pct": h.humidity_pct, "rain_chance_pct": h.precipitation_probability_pct,
            "precip_mm": h.precipitation_mm, "condition": h.condition,
        }
    return {
        "time": h.time, "temp": h.temperature_c, "feels_like": h.feels_like_c,
        "temp_unit": "°C", "wind": h.wind_speed_kmh, "wind_unit": "km/h",
        "humidity_pct": h.humidity_pct, "rain_chance_pct": h.precipitation_probability_pct,
        "precip_mm": h.precipitation_mm, "condition": h.condition,
    }


def _render_text(
    label: str, fc: Forecast, matched: HourForecast, window: list[HourForecast],
    units: Units, alternatives: list[str],
) -> str:
    m = _fmt_hour(matched, units)
    lines = [
        f"Location: {label} ({fc.latitude}, {fc.longitude}), timezone {fc.timezone}",
        f"Matched hour: {m['time']} local",
        f"  {m['temp']}{m['temp_unit']} (feels like {m['feels_like']}{m['temp_unit']}), "
        f"{m['condition']}, rain chance {m['rain_chance_pct']}%, "
        f"wind {m['wind']} {m['wind_unit']}, humidity {m['humidity_pct']}%",
        "Nearby hours:",
    ]
    for h in window:
        r = _fmt_hour(h, units)
        lines.append(
            f"  {r['time'][11:]}  {r['temp']:>5}{r['temp_unit']}  rain {r['rain_chance_pct']:>3}%  {r['condition']}"
        )
    if alternatives:
        lines.append(
            "Note: other places share this name: " + "; ".join(alternatives)
            + ". If the user meant one of these, call get_forecast_by_coordinates."
        )
    return "\n".join(lines)


def _render_json(
    label: str, fc: Forecast, matched: HourForecast, window: list[HourForecast],
    units: Units, alternatives: list[str],
) -> dict:
    return {
        "location": label,
        "latitude": fc.latitude,
        "longitude": fc.longitude,
        "timezone": fc.timezone,
        "units": units,
        "matched": _fmt_hour(matched, units),
        "window": [_fmt_hour(h, units) for h in window],
        "alternatives": alternatives,
    }


def _error(message: str) -> ToolResult:
    return ToolResult(content=message, is_error=True)


def _upstream_error(exc: UpstreamUnavailable) -> ToolResult:
    log.error("upstream unavailable: %s", exc)
    return _error(
        "The weather provider (Open-Meteo) is currently unavailable. "
        "Ask the user to try again in a minute. Do not invent a forecast."
    )
