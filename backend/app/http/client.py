"""Shared httpx.AsyncClient instances per upstream host with concurrency caps and retries.

We keep one client per host (TMDB, VidFast) so connection pooling works correctly. Each is
wrapped in an asyncio.Semaphore that bounds in-flight requests to that host — politeness for
the upstream and a soft cap on our own resource use.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.config import Settings, get_settings
from app.errors import UpstreamTimeout

USER_AGENT = "TeleFlixScraper/0.1 (+https://github.com/teleflix/scraper)"

_tmdb_client: httpx.AsyncClient | None = None
_vidfast_client: httpx.AsyncClient | None = None
_tmdb_semaphore: asyncio.Semaphore | None = None
_vidfast_semaphore: asyncio.Semaphore | None = None


def _build_client(
    base_url: str, settings: Settings, *, headers: dict[str, str]
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(settings.http_timeout_s),
        limits=httpx.Limits(
            max_connections=settings.max_concurrency_per_host * 2,
            max_keepalive_connections=settings.max_concurrency_per_host,
        ),
        headers={"User-Agent": USER_AGENT, **headers},
        follow_redirects=True,
    )


def get_tmdb_client() -> httpx.AsyncClient:
    global _tmdb_client, _tmdb_semaphore
    if _tmdb_client is None:
        settings = get_settings()
        headers: dict[str, str] = {"Accept": "application/json"}
        if settings.tmdb_api_key:
            headers["Authorization"] = f"Bearer {settings.tmdb_api_key}"
        _tmdb_client = _build_client(settings.tmdb_base_url, settings, headers=headers)
        _tmdb_semaphore = asyncio.Semaphore(settings.max_concurrency_per_host)
    return _tmdb_client


def get_vidfast_client() -> httpx.AsyncClient:
    global _vidfast_client, _vidfast_semaphore
    if _vidfast_client is None:
        settings = get_settings()
        _vidfast_client = _build_client(
            settings.vidfast_base_url,
            settings,
            headers={"Accept": "text/html,*/*;q=0.8"},
        )
        _vidfast_semaphore = asyncio.Semaphore(settings.max_concurrency_per_host)
    return _vidfast_client


def get_tmdb_semaphore() -> asyncio.Semaphore:
    if _tmdb_semaphore is None:
        get_tmdb_client()
    assert _tmdb_semaphore is not None
    return _tmdb_semaphore


def get_vidfast_semaphore() -> asyncio.Semaphore:
    if _vidfast_semaphore is None:
        get_vidfast_client()
    assert _vidfast_semaphore is not None
    return _vidfast_semaphore


async def close_clients() -> None:
    global _tmdb_client, _vidfast_client, _tmdb_semaphore, _vidfast_semaphore
    if _tmdb_client is not None:
        await _tmdb_client.aclose()
    if _vidfast_client is not None:
        await _vidfast_client.aclose()
    _tmdb_client = None
    _vidfast_client = None
    _tmdb_semaphore = None
    _vidfast_semaphore = None


def reset_clients_for_tests() -> None:
    """Test-only: drop singletons so respx routes apply to fresh clients."""
    global _tmdb_client, _vidfast_client, _tmdb_semaphore, _vidfast_semaphore
    _tmdb_client = None
    _vidfast_client = None
    _tmdb_semaphore = None
    _vidfast_semaphore = None


async def request_with_timeout(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    semaphore: asyncio.Semaphore,
    **kwargs: Any,
) -> httpx.Response:
    """Wrap a request with the per-host semaphore and translate timeouts to UpstreamTimeout."""
    async with semaphore:
        try:
            return await client.request(method, url, **kwargs)
        except httpx.TimeoutException as e:
            raise UpstreamTimeout(
                f"Upstream timed out: {client.base_url}{url}",
                details={"url": url, "method": method},
            ) from e
