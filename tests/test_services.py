"""Services layer: pure functions, geocoding, forecast fetching and caching."""

from datetime import datetime

import httpx
import pytest

from tests.conftest import ANCHOR, JAIPUR, FakeCache, forecast_payload
from weather_mcp.services.errors import LocationNotFound, OutOfForecastRange, UpstreamUnavailable
from weather_mcp.services.forecast import (
    Forecast,
    HourForecast,
    c_to_f,
    get_hourly_forecast,
    kmh_to_mph,
    round_coord,
    select_window,
)
from weather_mcp.services.geocoder import geocode, normalise


# --------------------------------------------------------------------------- #
# Pure functions: no fixtures needed
# --------------------------------------------------------------------------- #

def test_normalise_collapses_case_and_whitespace():
    assert normalise("  Jaipur,   INDIA ") == "jaipur, india"
    assert normalise("jaipur, india") == normalise("Jaipur, India")


def test_round_coord_groups_nearby_points():
    assert round_coord(26.9124) == round_coord(26.9149)
    assert round_coord(26.9124) != round_coord(26.9200)


def test_unit_conversions():
    assert c_to_f(0) == 32.0
    assert c_to_f(100) == 212.0
    assert kmh_to_mph(100) == 62.1


def _forecast(hours: int = 72, tz: str = "Asia/Kolkata") -> Forecast:
    p = forecast_payload(26.91, 75.79, timezone=tz, hours=hours)
    h = p["hourly"]
    return Forecast(
        latitude=26.91, longitude=75.79, timezone=tz,
        hours=[
            HourForecast(
                time=h["time"][i], temperature_c=h["temperature_2m"][i],
                feels_like_c=h["apparent_temperature"][i], humidity_pct=50,
                precipitation_probability_pct=h["precipitation_probability"][i],
                precipitation_mm=0.0, weather_code=1, wind_speed_kmh=10.0, wind_direction_deg=180,
            )
            for i in range(hours)
        ],
    )


def test_select_window_exact_hour():
    fc = _forecast()
    matched, window = select_window(fc, datetime(2026, 10, 10, 15, 0), window_hours=3)
    assert matched.time == "2026-10-10T15:00"
    assert [h.time[11:] for h in window] == ["12:00", "13:00", "14:00", "15:00", "16:00", "17:00", "18:00"]


def test_select_window_rounds_to_nearest_hour():
    fc = _forecast()
    matched, _ = select_window(fc, datetime(2026, 10, 10, 15, 40), window_hours=3)
    assert matched.time == "2026-10-10T16:00"


def test_select_window_clips_at_start_of_forecast():
    fc = _forecast()
    matched, window = select_window(fc, ANCHOR, window_hours=3)
    assert matched.time == "2026-10-10T00:00"
    assert len(window) == 4  # matched + 3 after, nothing before


def test_select_window_rejects_time_outside_range():
    fc = _forecast()
    with pytest.raises(OutOfForecastRange) as exc_info:
        select_window(fc, datetime(2026, 11, 1, 12, 0), window_hours=3)
    assert exc_info.value.earliest == "2026-10-10T00:00"
    assert exc_info.value.latest == "2026-10-12T23:00"


# --------------------------------------------------------------------------- #
# Geocoder: cache and upstream behaviour
# --------------------------------------------------------------------------- #

async def test_geocode_miss_then_hit(open_meteo, http, fake_cache):
    open_meteo.geocode.respond(json={"results": [JAIPUR]})

    first = await geocode("Jaipur", http=http, cache=fake_cache, cache_ttl_seconds=100)
    assert first[0].label == "Jaipur, Rajasthan, India"
    assert open_meteo.geocode.call_count == 1
    assert fake_cache.sets == [("geo:v1:jaipur", 100)]

    second = await geocode("  JAIPUR ", http=http, cache=fake_cache, cache_ttl_seconds=100)
    assert second == first
    assert open_meteo.geocode.call_count == 1  # served from cache


async def test_geocode_no_results(open_meteo, http, fake_cache):
    open_meteo.geocode.respond(json={"results": []})
    with pytest.raises(LocationNotFound):
        await geocode("Xyzzyville", http=http, cache=fake_cache, cache_ttl_seconds=100)
    assert fake_cache.sets == []  # negative results are not cached


async def test_geocode_timeout_becomes_upstream_unavailable(open_meteo, http, fake_cache):
    open_meteo.geocode.side_effect = httpx.ConnectTimeout("slow")
    with pytest.raises(UpstreamUnavailable):
        await geocode("Jaipur", http=http, cache=fake_cache, cache_ttl_seconds=100)


# --------------------------------------------------------------------------- #
# Forecast: retry, no-retry, cache
# --------------------------------------------------------------------------- #

async def test_forecast_retries_once_on_timeout(open_meteo, http, fake_cache):
    open_meteo.forecast.side_effect = [
        httpx.ReadTimeout("blip"),
        httpx.Response(200, json=forecast_payload(26.91, 75.79)),
    ]
    fc = await get_hourly_forecast(
        26.9124, 75.7873, http=http, cache=fake_cache, cache_ttl_seconds=10, forecast_days=3
    )
    assert open_meteo.forecast.call_count == 2
    assert len(fc.hours) == 72
    assert fake_cache.sets == [("fc:v1:26.91:75.79", 10)]


async def test_forecast_gives_up_after_second_timeout(open_meteo, http, fake_cache):
    open_meteo.forecast.side_effect = httpx.ReadTimeout("down")
    with pytest.raises(UpstreamUnavailable):
        await get_hourly_forecast(
            26.9124, 75.7873, http=http, cache=fake_cache, cache_ttl_seconds=10, forecast_days=3
        )
    assert open_meteo.forecast.call_count == 2


async def test_forecast_does_not_retry_4xx(open_meteo, http, fake_cache):
    open_meteo.forecast.respond(400, json={"reason": "bad params"})
    with pytest.raises(UpstreamUnavailable):
        await get_hourly_forecast(
            26.9124, 75.7873, http=http, cache=fake_cache, cache_ttl_seconds=10, forecast_days=3
        )
    assert open_meteo.forecast.call_count == 1


async def test_forecast_cache_hit_skips_network(open_meteo, http, fake_cache):
    open_meteo.forecast.respond(json=forecast_payload(26.91, 75.79))
    await get_hourly_forecast(26.9124, 75.7873, http=http, cache=fake_cache, cache_ttl_seconds=10, forecast_days=3)
    # Different raw coords, same rounded key -> same cache entry.
    await get_hourly_forecast(26.9149, 75.7851, http=http, cache=fake_cache, cache_ttl_seconds=10, forecast_days=3)
    assert open_meteo.forecast.call_count == 1
    assert fake_cache.gets == ["fc:v1:26.91:75.79", "fc:v1:26.91:75.79"]
