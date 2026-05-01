"""Cache subsystem — Redis when configured, in-process cachetools fallback otherwise."""

from app.cache.base import Cache
from app.cache.factory import build_cache, get_cache, reset_cache

__all__ = ["Cache", "build_cache", "get_cache", "reset_cache"]
