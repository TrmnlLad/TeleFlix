"""Per-session HLS segment pre-fetch ring.

Pattern adapted from `mafintosh/hls-buffer` (Node.js) — same idea, async
Python implementation. Each IPTV session keeps a small in-memory ring
of upcoming segments. When the player calls the segment endpoint:

  * Cache hit + done                  → serve from memory immediately.
  * Cache hit + in-flight upstream    → await the in-flight task's
                                        completion, then serve.
  * Cache miss                        → fetch synchronously + cache the
                                        result so a future re-fetch
                                        (rare) is also fast.

After every m3u8 fetch (initial acquire + every hls.js refetch every
~6s), `schedule_prefetch` walks the playlist and starts a background
task that pre-warms the next N un-cached segments sequentially. One
fetch in-flight at a time per session — never hammering upstream.

Why per-session and not per-stream-id? Because the upstream URL embeds
a per-session signed token that hls.js wouldn't share across players.
Each session's `cdn_host` + `path` are unique to that session.

Why a small ring (default 6)? hls.js typically buffers ~60s of segments
ahead; the upstream m3u8 lists ~5-10 future segments. A 6-entry ring is
more than the player will request before the next m3u8 refetch evicts
old entries. Memory: ~6 × 1-2MB = 6-12MB per session, bounded.

Cleanup is tied to the slot session lifecycle: `slot.release`,
`slot._evict` (preempt), and `slot.stop_reaper` all call
`drop_prefetcher(session_id)`. No periodic sweeps needed.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

from app.logging_config import get_logger

log = get_logger(__name__)

DEFAULT_RING_SIZE = 6
DEFAULT_PREFETCH_DEPTH = 3
DEFAULT_PER_FETCH_TIMEOUT_S = 15.0


@dataclass
class CachedSegment:
    """One segment slot. ``done_event`` fires once the upstream fetch
    completes (success OR error). Readers must await it before
    inspecting ``body`` / ``error``.
    """

    path: str
    body: bytes | None = None
    content_type: str = "video/mp2t"
    upstream_status: int = 0
    error: BaseException | None = None
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    fetched_at: float = 0.0


class SessionPrefetcher:
    """Pre-fetch ring for one IPTV session."""

    def __init__(
        self,
        session_id: str,
        cdn_host: str,
        *,
        ring_size: int = DEFAULT_RING_SIZE,
        prefetch_depth: int = DEFAULT_PREFETCH_DEPTH,
    ) -> None:
        self.session_id = session_id
        self.cdn_host = cdn_host.rstrip("/")
        self.ring_size = ring_size
        self.prefetch_depth = prefetch_depth
        self._cache: OrderedDict[str, CachedSegment] = OrderedDict()
        self._lock = asyncio.Lock()
        self._prefetch_task: asyncio.Task[None] | None = None
        # Track per-segment fetch tasks so close() can cancel them.
        # Without this, rapid channel-switching leaks tasks: each switch
        # drops the prefetcher but its in-flight per-segment fetches keep
        # holding httpx connections until they complete (up to 15s each).
        # 30 fast switches × ~9 in-flight tasks × 15s = pool saturation.
        # The set is mutated under self._lock; tasks self-discard via
        # done_callback (which runs on the loop thread, no lock needed).
        self._fetch_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def _track_task(self, task: asyncio.Task[None]) -> None:
        """Add a fetch task to the cancellation set + arrange for self-
        removal on completion. Caller can hold _lock or not — set ops
        are atomic under the GIL for asyncio's single-threaded loop."""
        self._fetch_tasks.add(task)
        task.add_done_callback(self._fetch_tasks.discard)

    async def get_or_fetch(
        self, path: str, client: httpx.AsyncClient
    ) -> CachedSegment:
        """Return the cache entry for ``path``, fetching synchronously
        if absent. Caller must ``await seg.done_event.wait()`` before
        reading ``seg.body``.
        """
        normalized = _normalize_path(path)
        async with self._lock:
            if self._closed:
                # Defensive: caller fell through after drop_prefetcher.
                # Return a transient entry that will fetch live. Don't
                # store it.
                return CachedSegment(path=normalized)
            cached = self._cache.get(normalized)
            # Zombie-failure retry: if a previous attempt completed with
            # an error (CancelledError from a walk cancellation, httpx
            # transport error, etc.), evict the failed seg and re-fetch.
            # Without this, a rapid m3u8-refresh cycle that interrupts a
            # walk leaves a failed seg in cache, and every subsequent
            # request for that path 502s until FIFO eviction makes room
            # for a fresh entry. Most often masked when ring is small;
            # surfaces under load.
            if (
                cached is not None
                and cached.done_event.is_set()
                and cached.error is not None
            ):
                del self._cache[normalized]
                cached = None
            if cached is not None:
                self._cache.move_to_end(normalized)
                return cached
            seg = CachedSegment(path=normalized)
            self._cache[normalized] = seg
            self._evict_old_locked()
            task = asyncio.create_task(
                self._fetch_one(seg, client),
                name=f"prefetch-segment-{self.session_id[:8]}",
            )
            self._track_task(task)
            return seg

    def schedule_prefetch(
        self, upcoming_paths: list[str], client: httpx.AsyncClient
    ) -> None:
        """Kick off the background warm-ahead task. Safe to call from
        any context — does NOT take the lock.

        Skip-if-running: if the previous walk task is still in flight
        when called again, SKIP scheduling a new one — let the previous
        walk finish.
        Cancelling the previous walk used to be the policy (to avoid
        stale playlists), but the walk's inline `await
        self._fetch_one(seg, client)` means the cancellation propagates
        INTO the in-flight segment fetch — which the player may be
        actively awaiting via `get_or_fetch`. That manifests as a
        `CancelledError` stored on the segment, a 502 returned to the
        player on the first segment, and a `brief-play-then-die`
        pattern (channel briefly displays, then ExoPlayer fragLoad
        fatal error, Activity finish, user back at the rail).
        Walks are 1-3s, m3u8 refreshes are every ~6s, so the rare
        case where two would overlap is benign — the next refresh
        will queue the next walk if the previous already finished,
        and any segment the player needs that wasn't pre-warmed will
        be fetched synchronously via `get_or_fetch`'s create-task
        fallback.
        """
        if self._closed:
            return
        if self._prefetch_task is not None and not self._prefetch_task.done():
            # Previous walk still warming segments — its in-flight
            # _fetch_one is likely the one the player is waiting on.
            # Skip; the next m3u8 refresh will catch any new paths.
            return
        self._prefetch_task = asyncio.create_task(
            self._prefetch_walk(list(upcoming_paths), client),
            name=f"prefetch-walk-{self.session_id[:8]}",
        )

    async def _prefetch_walk(
        self, paths: list[str], client: httpx.AsyncClient
    ) -> None:
        """Sequential pre-fetch of up to ``prefetch_depth`` un-cached
        paths from ``paths``. Bails if the player request beats us to a
        path (it's added itself to the cache; we skip it). One in-flight
        fetch at a time matches hls-buffer's pattern — keeps total
        upstream pressure low.
        """
        try:
            warmed = 0
            for raw in paths:
                if warmed >= self.prefetch_depth:
                    return
                if self._closed:
                    return
                path = _normalize_path(raw)
                async with self._lock:
                    seg = self._cache.get(path)
                    if seg is not None:
                        # Already known (in-flight or done — either way,
                        # serve path doesn't need our help).
                        continue
                    seg = CachedSegment(path=path)
                    self._cache[path] = seg
                    self._evict_old_locked()
                # Fetch outside the lock — this is the slow IO bit.
                await self._fetch_one(seg, client)
                warmed += 1
        except asyncio.CancelledError:
            # Replaced by a newer schedule_prefetch — fine.
            return

    async def _fetch_one(
        self, seg: CachedSegment, client: httpx.AsyncClient
    ) -> None:
        """Single GET; populate ``seg`` and fire its done_event."""
        base = self.cdn_host.rstrip("/")
        seg_path = seg.path if seg.path.startswith("/") else f"/{seg.path}"
        url = f"{base}{seg_path}"
        t0 = time.monotonic()
        try:
            r = await client.get(
                url,
                timeout=httpx.Timeout(
                    DEFAULT_PER_FETCH_TIMEOUT_S, connect=5.0, pool=5.0
                ),
                headers={"Accept": "*/*"},
            )
            seg.upstream_status = r.status_code
            seg.body = r.content
            seg.content_type = r.headers.get("content-type", "video/mp2t")
        except BaseException as e:  # noqa: BLE001 — want to capture cancellation too
            seg.error = e
        finally:
            seg.fetched_at = time.monotonic()
            seg.done_event.set()
            log.debug(
                "iptv_segment_prefetch_done",
                iptv_session_id=self.session_id[:8],
                path=seg.path,
                status=seg.upstream_status,
                elapsed_s=round(seg.fetched_at - t0, 2),
                bytes=len(seg.body) if seg.body else 0,
                error=str(seg.error) if seg.error else None,
                error_type=type(seg.error).__name__ if seg.error else None,
            )

    def _evict_old_locked(self) -> None:
        """Caller holds ``_lock``. FIFO eviction once the ring overflows.
        OrderedDict.popitem(last=False) pops the oldest insertion."""
        while len(self._cache) > self.ring_size:
            self._cache.popitem(last=False)

    def close(self) -> None:
        """Mark closed and cancel ALL in-flight tasks — both the warm-
        ahead walk and any per-segment fetches still running. Without
        cancelling per-segment fetches, rapid channel-switches leak
        httpx connections (each fetch lives up to PER_FETCH_TIMEOUT_S
        regardless of whether anyone is still reading the result).

        ``_fetch_one`` catches ``BaseException`` so the CancelledError
        propagates into ``seg.error``, the ``done_event`` fires, and
        any waiter on the segment endpoint gets a clean error response.
        """
        self._closed = True
        if self._prefetch_task is not None and not self._prefetch_task.done():
            self._prefetch_task.cancel()
        # Snapshot then cancel — set mutates as done_callbacks fire.
        for task in list(self._fetch_tasks):
            if not task.done():
                task.cancel()


# ---------- module-level registry ----------

_prefetchers: dict[str, SessionPrefetcher] = {}
_registry_lock = asyncio.Lock()


async def get_or_create_prefetcher(
    session_id: str, cdn_host: str
) -> SessionPrefetcher:
    """One prefetcher per session. If the session's ``cdn_host`` changes
    (token refresh path with a new CDN edge), drop the old ring and
    start fresh — old cached entries reference stale paths."""
    async with _registry_lock:
        existing = _prefetchers.get(session_id)
        if existing is not None and existing.cdn_host == cdn_host.rstrip("/"):
            return existing
        if existing is not None:
            existing.close()
        new = SessionPrefetcher(session_id, cdn_host)
        _prefetchers[session_id] = new
        return new


async def drop_prefetcher(session_id: str) -> None:
    """Tied to slot session lifecycle — called from slot.release /
    slot._evict / slot.stop_reaper."""
    async with _registry_lock:
        existing = _prefetchers.pop(session_id, None)
    if existing is not None:
        existing.close()


def shutdown_all() -> None:
    """Synchronous teardown — cancels every prefetcher's pending walk
    task and clears the registry. Called from slot.stop_reaper at
    lifespan finally and from test fixtures.
    """
    for p in _prefetchers.values():
        p.close()
    _prefetchers.clear()


def _normalize_path(path: str) -> str:
    """The m3u8 may list segments with or without a leading slash. The
    cache key is normalized so both forms collide on the same entry."""
    return path if path.startswith("/") else f"/{path}"
