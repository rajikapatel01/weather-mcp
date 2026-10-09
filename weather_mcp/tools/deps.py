"""Shared, long-lived clients for the tools layer.

One HTTP client and one Redis connection for the whole process. Creating them
per tool call would open a new TCP connection to Open-Meteo on every request,
which is slow and gets you rate-limited. Built lazily on first use so importing
the module has no side effects (tests can swap in fakes before anything is built).
"""

from dataclasses import dataclass

import httpx

from weather_mcp.config import Settings, get_settings
from weather_mcp.services.cache import Cache


@dataclass
class Deps:
    settings: Settings
    http: httpx.AsyncClient
    cache: Cache

    async def close(self) -> None:
        await self.http.aclose()
        await self.cache.close()


_deps: Deps | None = None


def get_deps() -> Deps:
    global _deps
    if _deps is None:
        s = get_settings()
        _deps = Deps(
            settings=s,
            http=httpx.AsyncClient(
                timeout=s.open_meteo_timeout_seconds,
                headers={"User-Agent": "weather-mcp/0.1 (+https://github.com)"},
            ),
            cache=Cache(s.redis_url),
        )
    return _deps


def set_deps(deps: Deps | None) -> None:
    """Test hook: inject fakes, or reset to None so the next call rebuilds."""
    global _deps
    _deps = deps
