"""Pytest fixtures: env, client, cache, respx mocks."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

# The IPTV slot code uses 0.0 as "never happened" for monotonic timestamps,
# which reads as "long ago" only once the machine has been up for a while.
# CI runners boot minutes before the tests run, so a few stale-age and
# backoff tests failed there and passed on the long-running server. Shift the
# clock the tests see so they never depend on the host's uptime. Done before
# any app import, so every module sees the same clock.
_host_monotonic = time.monotonic
time.monotonic = lambda: _host_monotonic() + 1_000_000.0  # type: ignore[assignment]

from app.cache.factory import reset_cache, set_cache  # noqa: E402
from app.cache.memory import MemoryCache  # noqa: E402
from app.config import reset_settings_cache  # noqa: E402
from app.http.client import close_clients, reset_clients_for_tests  # noqa: E402
from app.profiles.models import Base as ProfilesBase  # noqa: E402


@pytest.fixture(autouse=True)
def _set_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("ENVIRONMENT", "dev")
    monkeypatch.setenv("LOG_LEVEL", "WARNING")
    monkeypatch.setenv("TMDB_API_KEY", "test-token-not-real")
    monkeypatch.setenv("TMDB_BASE_URL", "https://api.themoviedb.org/3")
    monkeypatch.setenv("VIDFAST_BASE_URL", "https://vidfast.pro")
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("HTTP_TIMEOUT_S", "5")
    monkeypatch.setenv("MAX_CONCURRENCY_PER_HOST", "4")
    # Tests construct Settings() expecting clean state; the dev .env carries
    # live IPTV_ACCOUNTS / IPTV_PROFILES JSON. Force them empty so each
    # test that wants the JSON sets it explicitly via monkeypatch.
    monkeypatch.setenv("IPTV_ACCOUNTS", "")
    monkeypatch.setenv("IPTV_PROFILES", "")
    monkeypatch.setenv("IPTV_USERNAME", "")
    monkeypatch.setenv("IPTV_PASSWORD", "")
    monkeypatch.setenv("IPTV_HOSTS", "")
    reset_settings_cache()
    reset_clients_for_tests()
    reset_cache()
    yield
    reset_settings_cache()
    reset_cache()


@pytest.fixture
def memory_cache() -> MemoryCache:
    cache = MemoryCache()
    set_cache(cache)
    return cache


@pytest.fixture
async def profiles_session() -> AsyncIterator[AsyncSession]:
    """Per-test in-memory profiles SQLite via aiosqlite. Schema created
    via Base.metadata.create_all (no alembic) — fast for unit tests.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(ProfilesBase.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
async def client(memory_cache: MemoryCache) -> AsyncIterator[httpx.AsyncClient]:
    """An httpx.AsyncClient bound directly to our FastAPI app via ASGITransport.

    `memory_cache` is requested so an in-memory cache is installed before the app boots.
    """
    from app.main import app

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await close_clients()


@pytest.fixture
def tmdb_movie_search_payload() -> dict[str, Any]:
    return {
        "page": 1,
        "results": [
            {
                "id": 27205,
                "title": "Inception",
                "original_title": "Inception",
                "release_date": "2010-07-15",
                "popularity": 50.0,
            }
        ],
        "total_results": 1,
    }


@pytest.fixture
def tmdb_movie_external_ids() -> dict[str, Any]:
    return {"id": 27205, "imdb_id": "tt1375666"}


@pytest.fixture
def tmdb_tv_search_payload() -> dict[str, Any]:
    return {
        "page": 1,
        "results": [
            {
                "id": 48891,
                "name": "Brooklyn Nine-Nine",
                "original_name": "Brooklyn Nine-Nine",
                "first_air_date": "2013-09-17",
                "popularity": 80.0,
            }
        ],
        "total_results": 1,
    }


@pytest.fixture
def tmdb_tv_external_ids() -> dict[str, Any]:
    return {"id": 48891, "imdb_id": "tt2467372"}


@pytest.fixture
def tmdb_tv_season_payload() -> dict[str, Any]:
    return {
        "id": 1,
        "season_number": 3,
        "episodes": [
            {"episode_number": 1, "name": "New Captain"},
            {"episode_number": 2, "name": "The Funeral"},
        ],
    }


@pytest.fixture
def vidfast_ok_html() -> str:
    return (
        "<!doctype html><html><head><title>VidFast</title></head>"
        "<body><div id='__next'>player loading</div></body></html>"
    )


@pytest.fixture
def vidfast_cf_challenge_html() -> str:
    return (
        "<!doctype html><html><body>"
        "<div>Just a moment...</div>"
        "<script>cf-challenge thing</script>"
        "</body></html>"
    )


def _e2e_enabled() -> bool:
    return os.getenv("RUN_E2E", "").lower() in ("1", "true", "yes")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_e2e = pytest.mark.skip(reason="E2E disabled — set RUN_E2E=1 to enable.")
    for item in items:
        if "e2e" in item.keywords and not _e2e_enabled():
            item.add_marker(skip_e2e)


# Synthetic MPEG-TS body for IPTV segment-probe mocks (sync byte + padding).
# Packet-aligned MPEG-TS: 0x47 sync byte every 188 bytes, like a real
# segment. The proxy validates sync alignment (not just byte presence).
LIVE_TS_PROBE_BODY = (b"\x47" + b"\x00" * 187) * 16


def iptv_mock_upstream_segment(request: httpx.Request) -> httpx.Response | None:
    """Return a range-friendly TS segment response for mock transports."""
    if request.url.path.endswith(".ts") and "/hls/" in request.url.path:
        return httpx.Response(
            206,
            content=LIVE_TS_PROBE_BODY,
            headers={"content-type": "video/mp2t"},
        )
    return None
