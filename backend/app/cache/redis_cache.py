"""Redis cache adapter via redis.asyncio. Values are JSON-serialized."""

from __future__ import annotations

import json
from typing import Any

import redis.asyncio as redis

from app.logging_config import get_logger

log = get_logger(__name__)


class RedisCache:
    def __init__(self, url: str) -> None:
        self._client: redis.Redis = redis.from_url(url, decode_responses=True)

    async def get(self, key: str) -> Any | None:
        try:
            raw = await self._client.get(key)
        except redis.RedisError as e:
            log.warning("redis_get_failed", key=key, error=str(e))
            return None
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            log.warning("redis_value_not_json", key=key)
            return None

    async def set(self, key: str, value: Any, *, ttl: int) -> None:
        try:
            await self._client.set(key, json.dumps(value, default=str), ex=ttl)
        except redis.RedisError as e:
            log.warning("redis_set_failed", key=key, error=str(e))

    async def delete(self, key: str) -> None:
        try:
            await self._client.delete(key)
        except redis.RedisError as e:
            log.warning("redis_delete_failed", key=key, error=str(e))

    async def ping(self) -> bool:
        try:
            result = self._client.ping()
            # redis.asyncio.ping() returns Awaitable[bool] in async clients; the union annotation
            # in the stubs trips mypy, so we narrow at runtime.
            if hasattr(result, "__await__"):
                return bool(await result)
            return bool(result)
        except redis.RedisError:
            return False

    async def close(self) -> None:
        await self._client.aclose()
