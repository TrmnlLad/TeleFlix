"""Cache factory — returns Redis or in-memory adapter based on config."""

from __future__ import annotations

from app.cache.base import Cache
from app.cache.memory import MemoryCache
from app.config import Settings, get_settings

_cache: Cache | None = None


def build_cache(settings: Settings) -> Cache:
    if settings.use_redis:
        from app.cache.redis_cache import RedisCache

        return RedisCache(settings.redis_url)
    return MemoryCache()


def get_cache() -> Cache:
    global _cache
    if _cache is None:
        _cache = build_cache(get_settings())
    return _cache


def reset_cache() -> None:
    """Test-only: drop the singleton so a fresh cache can be installed."""
    global _cache
    _cache = None


def set_cache(cache: Cache) -> None:
    """Test-only: inject a cache instance."""
    global _cache
    _cache = cache
