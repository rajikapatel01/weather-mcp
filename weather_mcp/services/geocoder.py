"""Turn a place name into coordinates using Open-Meteo's geocoding API.

Free, no API key, global. We ask for several candidates so the tools layer can
tell the model when a name is ambiguous instead of silently guessing.
"""

import logging
import re
from dataclasses import dataclass, asdict

import httpx

from weather_mcp.services.cache import Cache
from weather_mcp.services.errors import LocationNotFound, UpstreamUnavailable

log = logging.getLogger(__name__)

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
MAX_CANDIDATES = 5


@dataclass(frozen=True)
class Place:
    name: str
    country: str
    admin1: str  # state / province / region, may be empty
    latitude: float
    longitude: float
    timezone: str
    population: int

    @property
    def label(self) -> str:
        parts = [self.name, self.admin1, self.country]
        return ", ".join(p for p in parts if p)


def normalise(name: str) -> str:
    """'  Jaipur,  India ' and 'jaipur, india' must hit the same cache key."""
    return re.sub(r"\s+", " ", name.strip().lower())


async def geocode(
    name: str,
    *,
    http: httpx.AsyncClient,
    cache: Cache,
    cache_ttl_seconds: int,
) -> list[Place]:
    """Return up to MAX_CANDIDATES places, best match first.

    Raises LocationNotFound if there are no matches and UpstreamUnavailable if
    the geocoding service cannot be reached.
    """
    key = f"geo:v1:{normalise(name)}"

    cached = await cache.get_json(key)
    if cached is not None:
        log.debug("geocode cache hit: %s", key)
        return [Place(**p) for p in cached]

    params = {"name": name, "count": MAX_CANDIDATES, "language": "en", "format": "json"}
    try:
        resp = await http.get(GEOCODE_URL, params=params)
        resp.raise_for_status()
    except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPStatusError) as exc:
        raise UpstreamUnavailable(f"geocoding: {exc}") from exc

    results = resp.json().get("results") or []
    if not results:
        raise LocationNotFound(name)

    places = [
        Place(
            name=r.get("name", ""),
            country=r.get("country", ""),
            admin1=r.get("admin1", ""),
            latitude=float(r["latitude"]),
            longitude=float(r["longitude"]),
            timezone=r.get("timezone", "UTC"),
            population=int(r.get("population") or 0),
        )
        for r in results
    ]

    await cache.set_json(key, [asdict(p) for p in places], cache_ttl_seconds)
    return places
