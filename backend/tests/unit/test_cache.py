"""In-memory cache adapter behavior."""

from __future__ import annotations

import asyncio

import pytest

from app.cache.memory import MemoryCache


async def test_set_and_get() -> None:
    c = MemoryCache()
    await c.set("k", {"v": 1}, ttl=60)
    assert await c.get("k") == {"v": 1}


async def test_get_missing() -> None:
    c = MemoryCache()
    assert await c.get("nope") is None


async def test_ttl_expiry() -> None:
    c = MemoryCache()
    await c.set("k", "v", ttl=1)
    await asyncio.sleep(1.1)
    assert await c.get("k") is None


async def test_delete() -> None:
    c = MemoryCache()
    await c.set("k", "v", ttl=60)
    await c.delete("k")
    assert await c.get("k") is None


async def test_ping() -> None:
    c = MemoryCache()
    assert await c.ping() is True


@pytest.mark.parametrize("value", [None, 0, "", [], {}])
async def test_falsy_values_round_trip(value: object) -> None:
    c = MemoryCache()
    await c.set("k", value, ttl=60)
    assert await c.get("k") == value
