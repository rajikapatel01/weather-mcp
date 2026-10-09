"""Thin async wrapper over Redis for JSON values with a TTL.

Design rule: the cache is an optimisation, never a dependency. If Redis is
unreachable, every call behaves like a cache miss and the tool still works,
just slower. A weather server must not go down because its cache did.
"""

import json
import logging
from typing import Any

import redis.asyncio as redis

log = logging.getLogger(__name__)


class Cache:
    def __init__(self, redis_url: str) -> None:
        # decode_responses=True means we get str back, not bytes.
        self._r = redis.from_url(redis_url, decode_responses=True, socket_timeout=1.0)

    async def get_json(self, key: str) -> Any | None:
        try:
            raw = await self._r.get(key)
        except redis.RedisError as exc:
            log.warning("cache get failed for %s: %s", key, exc)
            return None
        if raw is None:
            return None
        return json.loads(raw)

    async def set_json(self, key: str, value: Any, ttl_seconds: int) -> None:
        try:
            # EX sets the time-to-live. Redis deletes the key itself when it expires.
            await self._r.set(key, json.dumps(value), ex=ttl_seconds)
        except redis.RedisError as exc:
            log.warning("cache set failed for %s: %s", key, exc)

    async def close(self) -> None:
        await self._r.aclose()
