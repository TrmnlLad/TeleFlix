"""Channel-status prober — cheap pre-click availability for the rail.

The auth host's ``/live/{user}/{pass}/{N}.m3u8`` returns one of three shapes
without ever consuming the upstream slot:

* ``302 Found``  — channel is live; the redirect points to a CDN host (which
  WOULD consume a slot if followed). We do NOT follow.
* ``200 OK`` with ~162-byte placeholder body  — channel is in the catalogue
  but the upstream is currently serving the "channel offline" loop.
* ``5xx`` (502 typical) — stream id missing from the catalogue.

Confirmed empirically 2026-04-28: 5 sequential 302-only probes left
``active_cons`` at 0; a real acquire immediately afterwards still worked.

A process-global semaphore caps concurrency to ``CONCURRENCY`` so simultaneous
batch requests share one budget against the provider's nginx (some providers
throw 503 above ~30 in-flight).
"""

from __future__ import annotations

import asyncio
import time
from typing import Literal

import httpx

from app.cache.factory import get_cache
from app.config import get_settings
from app.iptv.failover import healthy_host
from app.logging_config import get_logger

log = get_logger(__name__)

Status = Literal["live", "down", "unknown"]

CONCURRENCY = 10
PROBE_TIMEOUT_S = 6.0
CACHE_TTL_S = 30 * 60  # 30 min — re-probe on next request after this

_PROBE_KEY_PREFIX = "iptv:probe:v2:"
_sem = asyncio.Semaphore(CONCURRENCY)
_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        settings = get_settings()
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(PROBE_TIMEOUT_S),
            headers={"User-Agent": settings.iptv_user_agent},
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=CONCURRENCY * 2,
                max_keepalive_connections=CONCURRENCY,
            ),
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _cache_key(stream_id: int) -> str:
    return f"{_PROBE_KEY_PREFIX}{stream_id}"


async def _probe_one(host: str, stream_id: int) -> Status:
    # Probes hit the auth host's m3u8 endpoint with credentials but DON'T
    # consume a slot upstream (verified empirically — see module docstring).
    # Always use accounts[0] — probing per-account would multiply requests
    # without changing the live/down/unknown answer (catalogue is shared).
    settings = get_settings()
    primary = settings.accounts[0]
    url = f"{host.rstrip('/')}/live/{primary.username}/{primary.password}/{stream_id}.m3u8"
    async with _sem:
        try:
            r = await _get_client().get(url)
        except httpx.HTTPError as e:
            log.debug("prober_http_error", iptv_stream_id=stream_id, error=str(e))
            return "unknown"
    if r.status_code in (301, 302):
        return "live"
    if r.status_code == 200:
        # Placeholder feed is ambiguous on this provider: it is used for
        # genuine off-air channels AND for account/session-limit decay.
        # Treat as advisory unknown so the rail never mass-disables
        # channels during a rate-limit storm.
        return "unknown"
    # 502 = catalogue miss, 503 = upstream nginx throttle, others = unclear.
    # Treat all as unknown so we don't poison the cache with false "down".
    return "unknown"


async def probe_streams(stream_ids: list[int]) -> dict[int, dict[str, object]]:
    """Probe the given stream ids and return ``{stream_id: {status, checked_at}}``.

    Hits cache first; only un-cached or expired entries make upstream calls.
    Persists every fresh result back into cache for ``CACHE_TTL_S``. Probes that
    fail with 503 (upstream throttling) are returned as ``unknown`` and NOT
    cached, so a later call retries them.
    """
    cache = get_cache()
    out: dict[int, dict[str, object]] = {}
    misses: list[int] = []
    for sid in stream_ids:
        cached = await cache.get(_cache_key(sid))
        if cached is not None:
            out[sid] = cached
        else:
            misses.append(sid)
    if not misses:
        return out
    settings = get_settings()
    host = await healthy_host(_get_client(), settings=settings)
    t0 = time.monotonic()
    results = await asyncio.gather(
        *(_probe_one(host, sid) for sid in misses),
        return_exceptions=True,
    )
    for sid, status in zip(misses, results, strict=True):
        if isinstance(status, BaseException):
            out[sid] = {"status": "unknown", "checked_at": int(time.time())}
            continue
        payload = {"status": status, "checked_at": int(time.time())}
        out[sid] = payload
        if status != "unknown":
            await cache.set(_cache_key(sid), payload, ttl=CACHE_TTL_S)
    log.info(
        "prober_batch_done",
        requested=len(stream_ids),
        cache_hit=len(stream_ids) - len(misses),
        probed=len(misses),
        elapsed_s=round(time.monotonic() - t0, 2),
    )
    return out
