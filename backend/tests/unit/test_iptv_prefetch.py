"""Unit tests for the per-session HLS segment pre-fetch ring."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.iptv import prefetch as iptv_prefetch
from app.iptv.prefetch import (
    DEFAULT_RING_SIZE,
    CachedSegment,
    SessionPrefetcher,
    drop_prefetcher,
    get_or_create_prefetcher,
    shutdown_all,
)


@pytest.fixture(autouse=True)
def _reset_prefetcher_registry() -> None:
    shutdown_all()
    yield
    shutdown_all()


def _mock_client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler)


# ---------- single fetch ----------


async def test_get_or_fetch_serves_body_from_upstream() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/seg1.ts")
        return httpx.Response(200, content=b"AAAA", headers={"content-type": "video/mp2t"})

    p = SessionPrefetcher("sid1", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg = await p.get_or_fetch("/hls/abc/seg1.ts", client)
        await seg.done_event.wait()
    assert seg.body == b"AAAA"
    assert seg.upstream_status == 200
    assert seg.error is None
    assert seg.content_type == "video/mp2t"


# ---------- in-flight fan-out ----------


async def test_in_flight_fetch_shared_between_callers() -> None:
    """Two concurrent get_or_fetch for the same path → same CachedSegment,
    one upstream request."""
    request_count = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        await asyncio.sleep(0.05)  # simulate slow upstream
        return httpx.Response(200, content=b"XYZ")

    p = SessionPrefetcher("sid2", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg_a, seg_b = await asyncio.gather(
            p.get_or_fetch("/hls/abc/seg.ts", client),
            p.get_or_fetch("/hls/abc/seg.ts", client),
        )
        await asyncio.gather(seg_a.done_event.wait(), seg_b.done_event.wait())
    assert seg_a is seg_b  # same CachedSegment
    assert request_count == 1  # ONE upstream hit despite TWO callers


# ---------- ring eviction ----------


async def test_ring_evicts_oldest_when_overflowing() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x")

    ring_size = 3
    p = SessionPrefetcher(
        "sid3", "http://cdn.example.com", ring_size=ring_size
    )
    async with _mock_client(httpx.MockTransport(handle)) as client:
        for i in range(ring_size + 2):
            seg = await p.get_or_fetch(f"/hls/abc/seg{i}.ts", client)
            await seg.done_event.wait()
    # Cache shouldn't exceed ring_size
    assert len(p._cache) == ring_size
    # Oldest entries got evicted (FIFO)
    assert "/hls/abc/seg0.ts" not in p._cache
    assert "/hls/abc/seg1.ts" not in p._cache
    assert "/hls/abc/seg4.ts" in p._cache


# ---------- prefetch walk ----------


async def test_schedule_prefetch_warms_first_n_segments() -> None:
    fetched: list[str] = []

    async def handle(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        return httpx.Response(200, content=b"data")

    p = SessionPrefetcher(
        "sid4", "http://cdn.example.com", prefetch_depth=2
    )
    async with _mock_client(httpx.MockTransport(handle)) as client:
        # 5 upcoming paths — only first 2 should be warmed
        paths = [f"/hls/abc/seg{i}.ts" for i in range(5)]
        p.schedule_prefetch(paths, client)
        # Wait for the walk to complete
        assert p._prefetch_task is not None
        await p._prefetch_task
    assert sorted(fetched) == sorted(paths[:2])
    # First two are now in cache, fully done
    for path in paths[:2]:
        assert p._cache[path].done_event.is_set()


# ---------- error path ----------


async def test_upstream_error_captured_in_seg_status() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    p = SessionPrefetcher("sid5", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg = await p.get_or_fetch("/hls/abc/expired.ts", client)
        await seg.done_event.wait()
    assert seg.upstream_status == 403
    assert seg.error is None  # transport succeeded; status is the signal


async def test_upstream_exception_captured_in_seg_error() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream down")

    p = SessionPrefetcher("sid6", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg = await p.get_or_fetch("/hls/abc/seg.ts", client)
        await seg.done_event.wait()
    assert seg.error is not None
    assert "upstream down" in str(seg.error)


# ---------- registry ----------


async def test_get_or_create_prefetcher_recycles_on_cdn_change() -> None:
    p1 = await get_or_create_prefetcher("sid-a", "http://cdn1.example.com")
    p2 = await get_or_create_prefetcher("sid-a", "http://cdn1.example.com")
    assert p1 is p2  # same cdn_host → recycled

    p3 = await get_or_create_prefetcher("sid-a", "http://cdn2.example.com")
    assert p3 is not p1  # cdn changed → new instance
    assert p1._closed  # old one is closed


async def test_drop_prefetcher_removes_entry() -> None:
    await get_or_create_prefetcher("sid-b", "http://cdn.example.com")
    await drop_prefetcher("sid-b")
    # Drop again — idempotent
    await drop_prefetcher("sid-b")


# ---------- path normalization ----------


async def test_close_cancels_in_flight_per_segment_fetches() -> None:
    """Rapid channel-switching drops prefetchers via slot.release/_evict.
    Without per-segment task tracking, in-flight upstream fetches keep
    holding httpx connections until the per-fetch timeout. close() must
    cancel them all so the connection pool stays sized."""
    started = asyncio.Event()
    block_until_cancelled = asyncio.Event()

    async def slow_handle(request: httpx.Request) -> httpx.Response:
        started.set()
        # Simulate a slow upstream that's still in flight when we close.
        await block_until_cancelled.wait()
        return httpx.Response(200, content=b"too late")

    p = SessionPrefetcher("sid-cancel", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(slow_handle)) as client:
        seg = await p.get_or_fetch("/hls/abc/seg.ts", client)
        # Wait until the fetch task actually entered the upstream call.
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert len(p._fetch_tasks) == 1
        # Drop the prefetcher mid-fetch.
        p.close()
        # done_event must fire (with cancelled error captured) so any
        # waiting endpoint gets a clean error path, not a hang.
        await asyncio.wait_for(seg.done_event.wait(), timeout=1.0)
    assert seg.error is not None
    assert isinstance(seg.error, asyncio.CancelledError)
    # The done_callback removes the cancelled task from the set on the
    # next loop tick. Yield once so the callback runs.
    await asyncio.sleep(0)
    assert len(p._fetch_tasks) == 0


async def test_zombie_failed_seg_evicted_and_refetched_on_next_request() -> None:
    """A previous fetch that failed (e.g. walk cancellation propagated
    CancelledError into _fetch_one) leaves a failed seg in cache. The
    next get_or_fetch must evict that zombie and start a fresh fetch
    rather than serving the stale error."""
    call_count = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, content=b"DATA")

    p = SessionPrefetcher("sid-zombie", "http://cdn.example.com")
    # Manually plant a zombie with error.
    zombie = CachedSegment(path="/hls/abc/seg.ts")
    zombie.error = asyncio.CancelledError()
    zombie.done_event.set()
    p._cache["/hls/abc/seg.ts"] = zombie

    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg = await p.get_or_fetch("/hls/abc/seg.ts", client)
        # New fetch must have started — wait for it.
        await seg.done_event.wait()
    assert seg is not zombie
    assert seg.error is None
    assert seg.body == b"DATA"
    assert call_count == 1


async def test_path_with_or_without_leading_slash_collide() -> None:
    request_count = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(200, content=b"x")

    p = SessionPrefetcher("sid7", "http://cdn.example.com")
    async with _mock_client(httpx.MockTransport(handle)) as client:
        seg_a = await p.get_or_fetch("/hls/abc/seg.ts", client)
        await seg_a.done_event.wait()
        seg_b = await p.get_or_fetch("hls/abc/seg.ts", client)  # no leading /
        await seg_b.done_event.wait()
    assert seg_a is seg_b
    assert request_count == 1
