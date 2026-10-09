"""Fetch hourly forecasts from Open-Meteo and pick the hours a user asked for.

Two responsibilities, kept as separate functions:
  1. get_hourly_forecast: network + cache. One entry per rounded location,
     holding the full 16-day hourly payload in metric units.
  2. select_window: pure computation. Given a forecast and a requested local
     time, return the hours around it. No I/O, trivially testable.
"""

import logging
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from weather_mcp.services.cache import Cache
from weather_mcp.services.errors import OutOfForecastRange, UpstreamUnavailable

log = logging.getLogger(__name__)

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
HOURLY_FIELDS = [
    "temperature_2m",
    "apparent_temperature",
    "relative_humidity_2m",
    "precipitation_probability",
    "precipitation",
    "weather_code",
    "wind_speed_10m",
    "wind_direction_10m",
]

# WMO weather interpretation codes, as documented by Open-Meteo.
WEATHER_CODES = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "depositing rime fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "dense drizzle",
    56: "light freezing drizzle", 57: "dense freezing drizzle",
    61: "slight rain", 63: "moderate rain", 65: "heavy rain",
    66: "light freezing rain", 67: "heavy freezing rain",
    71: "slight snow", 73: "moderate snow", 75: "heavy snow", 77: "snow grains",
    80: "slight rain showers", 81: "moderate rain showers", 82: "violent rain showers",
    85: "slight snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with slight hail", 99: "thunderstorm with heavy hail",
}


@dataclass(frozen=True)
class HourForecast:
    time: str  # local ISO time, e.g. "2026-10-09T15:00"
    temperature_c: float
    feels_like_c: float
    humidity_pct: int
    precipitation_probability_pct: int
    precipitation_mm: float
    weather_code: int
    wind_speed_kmh: float
    wind_direction_deg: int

    @property
    def condition(self) -> str:
        return WEATHER_CODES.get(self.weather_code, f"code {self.weather_code}")


@dataclass(frozen=True)
class Forecast:
    latitude: float
    longitude: float
    timezone: str
    hours: list[HourForecast]


def round_coord(value: float) -> float:
    """Two decimals is about 1.1 km. Enough to share cache entries within a city."""
    return round(value, 2)


async def get_hourly_forecast(
    latitude: float,
    longitude: float,
    *,
    http: httpx.AsyncClient,
    cache: Cache,
    cache_ttl_seconds: int,
    forecast_days: int,
) -> Forecast:
    """Return the full hourly forecast for a location, cached per rounded coordinate."""
    lat, lon = round_coord(latitude), round_coord(longitude)
    key = f"fc:v1:{lat}:{lon}"

    cached = await cache.get_json(key)
    if cached is not None:
        log.debug("forecast cache hit: %s", key)
        return Forecast(
            latitude=cached["latitude"],
            longitude=cached["longitude"],
            timezone=cached["timezone"],
            hours=[HourForecast(**h) for h in cached["hours"]],
        )

    params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": ",".join(HOURLY_FIELDS),
        "timezone": "auto",  # Open-Meteo returns times in the location's own zone
        "forecast_days": forecast_days,
    }

    payload = await _fetch_with_one_retry(http, params)

    h = payload["hourly"]
    hours = [
        HourForecast(
            time=h["time"][i],
            temperature_c=h["temperature_2m"][i],
            feels_like_c=h["apparent_temperature"][i],
            humidity_pct=h["relative_humidity_2m"][i],
            precipitation_probability_pct=h["precipitation_probability"][i] or 0,
            precipitation_mm=h["precipitation"][i],
            weather_code=h["weather_code"][i],
            wind_speed_kmh=h["wind_speed_10m"][i],
            wind_direction_deg=h["wind_direction_10m"][i],
        )
        for i in range(len(h["time"]))
    ]
    forecast = Forecast(latitude=lat, longitude=lon, timezone=payload["timezone"], hours=hours)

    await cache.set_json(
        key,
        {"latitude": lat, "longitude": lon, "timezone": forecast.timezone,
         "hours": [asdict(x) for x in hours]},
        cache_ttl_seconds,
    )
    return forecast


async def _fetch_with_one_retry(http: httpx.AsyncClient, params: dict) -> dict:
    """A single retry absorbs transient blips. Anything worse becomes UpstreamUnavailable."""
    last_exc: Exception | None = None
    for attempt in (1, 2):
        try:
            resp = await http.get(FORECAST_URL, params=params)
            resp.raise_for_status()
            return resp.json()
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
            log.warning("open-meteo attempt %d failed: %s", attempt, exc)
        except httpx.HTTPStatusError as exc:
            # 4xx is our bug, not a blip. Don't retry, surface it.
            raise UpstreamUnavailable(f"forecast: HTTP {exc.response.status_code}") from exc
    raise UpstreamUnavailable(f"forecast: {last_exc}") from last_exc


def select_window(
    forecast: Forecast,
    requested_local: datetime | None,
    *,
    window_hours: int,
) -> tuple[HourForecast, list[HourForecast]]:
    """Pick the hour nearest to the requested local time plus neighbours either side.

    `requested_local` is naive, interpreted in the forecast's timezone. None means now.
    Returns (matched_hour, window) where window includes the matched hour.
    """
    tz = ZoneInfo(forecast.timezone)
    if requested_local is None:
        requested_local = datetime.now(tz).replace(tzinfo=None)

    times = [datetime.fromisoformat(h.time) for h in forecast.hours]
    earliest, latest = times[0], times[-1]
    if not (earliest - timedelta(minutes=30) <= requested_local <= latest + timedelta(minutes=30)):
        raise OutOfForecastRange(
            requested=requested_local.isoformat(timespec="minutes"),
            earliest=earliest.isoformat(timespec="minutes"),
            latest=latest.isoformat(timespec="minutes"),
        )

    idx = min(range(len(times)), key=lambda i: abs(times[i] - requested_local))
    lo, hi = max(0, idx - window_hours), min(len(times), idx + window_hours + 1)
    return forecast.hours[idx], forecast.hours[lo:hi]


def c_to_f(c: float) -> float:
    return round(c * 9 / 5 + 32, 1)


def kmh_to_mph(kmh: float) -> float:
    return round(kmh * 0.621371, 1)
