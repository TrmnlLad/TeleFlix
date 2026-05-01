"""In-process TTL cache using cachetools. Used when REDIS_URL is unset."""

from __future__ import annotations

from typing import Any

from cachetools import TTLCache


class MemoryCache:
    """Fallback cache for dev / single-process deploys.

    cachetools.TTLCache uses a single TTL per cache instance, but we want per-key TTLs.
    We work around that by storing each value with its expiry timestamp and lazily checking
    on get(). Total entry cap prevents unbounded growth.
    """

    def __init__(self, *, max_entries: int = 10_000) -> None:
        # cachetools enforces a single TTL per cache; per-key expiry below is authoritative,
        # this is just an upper bound that bounds memory if a key is never re-read.
        self._store: TTLCache[str, tuple[float, Any]] = TTLCache(maxsize=max_entries, ttl=86_400)

    async def get(self, key: str) -> Any | None:
        import time

        item = self._store.get(key)
        if item is None:
            return None
        expires_at, value = item
        if expires_at < time.time():
            self._store.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: Any, *, ttl: int) -> None:
        import time

        self._store[key] = (time.time() + ttl, value)

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        self._store.clear()
