"""IPTV stream proxy — `/iptv/stream/*` and `/iptv/probe/{stream_id}`.

Implements the §5.4.1 lifecycle: acquire slot, follow the 302 to the CDN host,
capture the per-request signed token, rewrite segment URLs in the m3u8 body so
the player flows segments through us, stream segments through with the right
headers and Range forwarding.

Five endpoints (§5.4.3):
    GET  /iptv/stream/live/{stream_id}.m3u8       acquire + mint + rewrite
    GET  /iptv/stream/segment/{session_id}/{path:path}   stream a TS segment
    POST /iptv/stream/release/{session_id}        idempotent slot release (sendBeacon)
    POST /iptv/stream/refresh/{session_id}        re-mint token (no slot acquire)
    GET  /iptv/probe/{stream_id}                  cheap up/down check, no slot
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import IPTVChannelMissing, IPTVSlotBusyUpstream
from app.iptv import failover
from app.iptv import prefetch as iptv_prefetch
from app.iptv import slot
from app.iptv.accounts import find_account
from app.iptv.client import get_xtream  # noqa: F401 — kept for future use, harmless
from app.iptv.deps import require_profile
from app.iptv.failover import healthy_host, invalidate_host
from app.logging_config import get_logger

router = APIRouter(prefix="/iptv", tags=["iptv"])
log = get_logger(__name__)

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "origin",
    "referer",
    "cookie",
}

_SESSION_TTL_S = 600
_PROBE_CACHE_TTL_S = 60
# Pattern for relative segment URLs in the upstream m3u8: '/hls/{32hex}/{file}.ts'
_SEGMENT_PATH_RE = re.compile(r"^(/hls/[A-Za-z0-9]+/[^/\s]+)$", re.MULTILINE)
# Minimum bytes for a live TS segment range probe. Provider offline
# stubs (`black.ts`) and HTML error pages are << 2KB; real segments
# are megabytes but we only range-fetch the first 8KB.
_MIN_LIVE_SEGMENT_BYTES = 2048
# Acquire-only segment validation — must stay well under
# ``_FETCH_DEADLINE_S`` so host rotation still has budget.
_SEGMENT_PROBE_TIMEOUT_S = 3.0
_SEGMENT_PROBE_RANGE = "bytes=0-8191"
_SEGMENT_PROXY_WAIT_S = 22.0


# Per-stream "this channel is offline" verdict cache. Once both
# accounts have confirmed the channel is in placeholder state (all 4
# hosts on each account returned the 162-byte offline indicator), we
# cache the verdict for `_OFFLINE_VERDICT_TTL_S` and short-circuit
# subsequent m3u8 requests for the same stream — they raise
# IPTVChannelMissing immediately without polling any host.
#
# Why this matters: without the cache, every m3u8 refresh during a
# placeholder cascade fires 4 (hosts) × 2 (accounts) = 8 authenticated
# upstream calls. The HLS player refreshes every ~6-10s → 48-80
# provider auth calls per minute → the provider's per-account session
# counter saturates and emits 458 cascades on BOTH our accounts.
# Observed 2026-06-02 01:39-01:45 stream 552939: 1,979 placeholder
# rotation events in ~6 minutes, both accounts in continuous
# cooldown, sessions dying after 1-3 minutes instead of lasting hours.
#
# TTL is 90s — outlives the frontend's circuit-open retry cadence
# (`retry_after_s + 2s`, typically 32-62s) so a mid-stream outage does
# NOT re-walk every auth host on every auto-retry. Observed 2026-07-16:
# with the old 25s TTL, each LivePage retry after ~32s found the verdict
# expired and burned 11 host × auth calls, locking the provider into a
# sustained 403/458 storm and stranding the APK on "syncing".
_OFFLINE_VERDICT_TTL_S = 90.0
_offline_verdict_until: dict[int, float] = {}


# ── Per-request latency budget (2026-06-10 freeze fix) ─────────────
# Wall-clock ceiling for ONE m3u8 acquire/refresh, INCLUDING host
# rotation and one account rotation. The provider's dead hosts sit
# behind nginx that returns its 502 only after its OWN ~10s upstream
# timeout; iterating 4 hosts × 2 accounts with no ceiling produced
# 120-160s hangs (observed 2026-06-10 16:19-16:21 UTC — req 406e29d2
# = 127s, req 4870b289 = 160s). That's long past any HLS player's
# patience: ExoPlayer's loader gave up (~50s) and surfaced a "Source
# error" (the freeze), and the NEXT channel's acquire hit the same
# wall, leaving the UI stuck on "Acquiring stream slot…" for minutes.
# Bounding the whole operation turns that into a fast transient the
# stale-serve + circuit-open auto-retry path already rides out. 8s is
# comfortably under ExoPlayer's cold-start watchdog (15s) and hls.js's
# manifestLoadingTimeOut (15s), so the player never times out on us.
#
# 2026-06-10 (v2): this is a PER-CALL budget — the initial fetch AND
# each account-rotation retry each get their own fresh
# `_FETCH_DEADLINE_S`. An earlier version SHARED one budget across the
# rotation, so a single slow host on the bound account ate the whole
# thing and rotation to the OTHER account never ran → every channel
# stuck on "Acquiring slot". With dead hosts now failing fast (no
# double-retry on timeout), each account gets a fair host sweep; the
# total only approaches 2× this in a genuine all-hosts-all-accounts
# outage, where nothing would have played anyway.
_FETCH_DEADLINE_S = 10.0
# Per-attempt timeout for the auth-host 302 and the CDN m3u8-body
# fetch. A live host 302s in well under 1s; a dead host only "answers"
# when its nginx finally times out its dead backend (~10s). 4s is
# generous for any healthy host yet abandons a dead one with budget
# left to try the next. NOT applied to segment streaming — segments
# keep the long idle timeout (they legitimately stream for seconds).
_M3U8_AUTH_TIMEOUT_S = 4.0
_M3U8_AUTH_HTTPX_TIMEOUT = httpx.Timeout(_M3U8_AUTH_TIMEOUT_S)


def _cdn_refresh_deferred_busy(*, upstream_status: int) -> IPTVSlotBusyUpstream:
    """Player poll path: CDN token refresh failed — do NOT fall through to
    provider auth hosts. Caller serves the last good rewritten playlist."""
    return IPTVSlotBusyUpstream(
        "CDN playlist refresh deferred — continuing on cached segments.",
        details={
            "code": "iptv_slot_busy_upstream",
            "upstream_status": upstream_status,
            "circuit_open": True,
            "retry_after_s": 15.0,
            "reason": "cdn_refresh_deferred",
        },
    )


def _record_offline_verdict(stream_id: int) -> None:
    """Mark a stream as offline-at-the-provider for the next TTL window.

    Called after a full both-accounts × all-hosts rotation confirms
    every endpoint is returning the placeholder. Subsequent requests
    for the same stream short-circuit via `_check_offline_verdict`.
    """
    _offline_verdict_until[stream_id] = time.monotonic() + _OFFLINE_VERDICT_TTL_S


def _check_offline_verdict(stream_id: int, *, session_id: str = "") -> float | None:
    """Return remaining TTL seconds if `stream_id` has a fresh offline
    verdict, else None. Self-prunes expired entries.

    ``session_id``: when provided and the given session has NEVER served
    a real playlist (fresh acquire), the verdict is ignored — a verdict
    set by a different session (e.g. token-expired segment failures on a
    now-dead session) must not kill a brand-new re-acquire. The new
    session should probe the provider fresh rather than inherit another
    session's cached failure.
    """
    expires_at = _offline_verdict_until.get(stream_id)
    if expires_at is None:
        return None
    remaining = expires_at - time.monotonic()
    if remaining <= 0:
        _offline_verdict_until.pop(stream_id, None)
        return None
    # Fresh-session carve-out: a session with no good-m3u8 history is
    # a brand-new re-acquire. Don't let another session's segment-failure
    # verdict kill it — let the new session probe the provider.
    if session_id and slot.last_good_m3u8_age(session_id) is None:
        return None
    return remaining


def _clear_offline_verdict(stream_id: int) -> None:
    """Drop the verdict — call on every successful fetch so a
    recovered channel resumes serving immediately without waiting for
    the TTL to expire.
    """
    _offline_verdict_until.pop(stream_id, None)


# RECENT-PLAYBACK TRUST WINDOW. A both-accounts-placeholder result is
# only trusted as "channel offline" when the session has NOT served a
# real playlist within this window. Rationale: the panel serves the
# SAME placeholder playlist when an account is over its connection
# limit as when a channel is off-air (observed 2026-06-02 16:58 —
# backup got the 162-byte black.ts while primary served a 528-byte
# live playlist for the same stream at the same instant; re-observed
# 2026-06-10 02:45 & 03:32 UTC — stream 552939 branded offline
# mid-watch after 31/36 min, then acquired cleanly minutes later).
# Mid-stream, the expired-token re-auth races the provider's session-
# counter decay (~30-120s), so BOTH accounts can be over-limit at
# once → both "vote placeholder" → false offline verdict → fatal 404
# → LivePage kills auto-retry (IPTV_CHANNEL_MISSING is in its
# non-retryable set) → user kicked at the ~30-50min token-expiry
# mark with "channel isn't available". A channel that demonstrably
# served frames minutes ago is overwhelmingly more likely
# rate-limited than off-air, so those surface as IPTVSlotBusyUpstream
# (circuit_open) and the Reconnecting auto-retry rides out the decay.
# A genuinely-dead channel stops refreshing the timestamp, ages out
# of the window, and the hard offline UX returns — bounded delay.
_RECENT_PLAYBACK_TRUST_WINDOW_S = 300.0
# Matches the observed floor of the provider's session-counter decay
# (~30s) — one Reconnecting cycle usually lands after the counter has
# released the dead session.
_RECENT_PLAYBACK_RETRY_AFTER_S = 30.0
# Extended-outage backoff. Once an actively-polling session has gone
# longer than `_RECENT_PLAYBACK_TRUST_WINDOW_S` without a good playlist,
# the channel is genuinely down at the provider (not a decay blip). We
# keep the verdict RETRYABLE (circuit_open) so the client self-recovers
# the instant the channel returns — even hours later — but stretch the
# retry window so we stop hammering the provider's auth hosts every 30s
# for the whole outage. The frontend's persistent slow auto-retry rides
# this out; see `CIRCUIT_SLOW_RETRY_INTERVAL_MS` in live-page.tsx.
_EXTENDED_OUTAGE_RETRY_AFTER_S = 60.0


def _busy_if_recently_streaming(
    *, stream_id: int, session_id: str
) -> "IPTVSlotBusyUpstream | None":
    """Reclassify an all-placeholder "channel offline" verdict as a
    retryable transient when this session served a real playlist
    within the trust window. Returns the IPTVSlotBusyUpstream to
    raise, or None when the verdict should stand (fresh acquire /
    playback too long ago).
    """
    # Active-session carve-out: ExoPlayer/hls.js polls every
    # target-duration (~6s) so ``last_seen_at`` stays fresh even when
    # ``last_good_m3u8_at`` is hundreds of seconds old during prolonged
    # stale-serve (observed v50: 595s stale_age + cached offline
    # verdict → IPTVChannelMissing on HLS poll → 404 → player death
    # spiral). A session that is still polling is not "genuinely off".
    bound = slot.lookup(session_id)
    if bound is not None:
        seen_age = time.monotonic() - bound.last_seen_at
        good_age = slot.last_good_m3u8_age(session_id)
        if seen_age < 120.0 and good_age is not None and good_age > _STALE_AUTH_REFRESH_MIN_AGE_S:
            # Escalate the backoff once the outage has clearly outlived a
            # transient decay blip. Previously this branch returned the
            # 30s transient FOREVER as long as the player kept polling
            # (`seen_age < 120`) — with no upper bound on `good_age`, a
            # genuinely-dead channel that ExoPlayer keeps polling every
            # ~6s was reclassified as "syncing" indefinitely (observed
            # 2026-07-16 stream 552872: last_good_m3u8_age grew 52s →
            # 318s+ while the client stayed pinned on "syncing your
            # session" and hammered the provider every 30s). Keep it
            # retryable so the client self-recovers when the channel
            # returns, but stretch retry_after during the extended
            # outage so we stop the 30s auth-host storm.
            extended = good_age > _RECENT_PLAYBACK_TRUST_WINDOW_S
            retry_after = (
                _EXTENDED_OUTAGE_RETRY_AFTER_S if extended else _RECENT_PLAYBACK_RETRY_AFTER_S
            )
            reason = "extended_provider_outage" if extended else "active_session_offline_verdict"
            log.warning(
                "iptv_m3u8_offline_reclassified_active_session",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                last_seen_age_s=round(seen_age, 1),
                last_good_m3u8_age_s=round(good_age, 1),
                extended_outage=extended,
            )
            return IPTVSlotBusyUpstream(
                "The provider flagged this channel offline while the "
                "player is still polling — on this panel that's usually "
                "a transient auth/CDN blip during long stale-serve, not "
                "a real outage. Auto-retry will probe again shortly.",
                details={
                    "code": "iptv_slot_busy_upstream",
                    "upstream_status": 458,
                    "circuit_open": True,
                    "retry_after_s": retry_after,
                    "reason": reason,
                    "last_seen_age_s": round(seen_age, 1),
                    "last_good_m3u8_age_s": round(good_age, 1),
                },
            )

    age = slot.last_good_m3u8_age(session_id)
    if age is None or age > _RECENT_PLAYBACK_TRUST_WINDOW_S:
        return None
    log.warning(
        "iptv_m3u8_offline_reclassified_recent_playback",
        iptv_session_id=session_id[:8],
        iptv_stream_id=stream_id,
        last_good_m3u8_age_s=round(age, 1),
    )
    return IPTVSlotBusyUpstream(
        "The provider returned its placeholder feed mid-stream — on this "
        "panel that's the over-connection-limit response while the expired "
        "session decays, not a channel outage. Auto-retry will pick up "
        "shortly.",
        details={
            "code": "iptv_slot_busy_upstream",
            "upstream_status": 458,
            "circuit_open": True,
            "retry_after_s": _RECENT_PLAYBACK_RETRY_AFTER_S,
            "reason": "placeholder_during_recent_playback",
            "last_good_m3u8_age_s": round(age, 1),
        },
    )


# Per-account in-flight Lock for auth-host calls.
#
# The provider (Xtream-Codes-style) enforces `max_connections=1` per
# account: a 458 fires when TWO simultaneous authenticated requests
# touch the same account. Without serialization, two coroutines that
# both call `_fetch_and_rewrite_m3u8(account_id="primary")` at the
# same instant — exactly what React Query's parallel refetches +
# JS-side `/refresh` + player m3u8 refresh look like to the backend —
# end up firing two concurrent auth calls and the second one 458s.
# The user-visible symptom: streams die after 2-3 minutes on the same
# account that worked for the prior 2 minutes, because at some moment
# two coroutines raced. This is the load-bearing fix for the
# 2026-06-02 "stream lasted <3 min" reports — confirmed by raw curl
# against the provider showing `primary` worked fine the moment after
# our backend's 458'd it.
#
# Lazy-allocated per account_id. The lock is held ONLY around the
# upstream auth + CDN fetch (typically 100-400ms). Different accounts
# don't block each other — each has its own lock, so the bound
# account and the prewarm-fallback account can fetch in parallel.
_account_inflight_locks: dict[str, asyncio.Lock] = {}
# Serializes lazy allocation of per-account inflight locks. Two
# coroutines calling `_get_account_inflight_lock` for the same new
# account_id simultaneously would otherwise each create their own
# Lock, defeating the serialization the lock is meant to provide.
# `threading.Lock` (not `asyncio.Lock`) is safe here — all asyncio
# runs in one thread, and we never `await` while holding it.
_locks_init_lock = threading.Lock()

# Per-(session_id, account_id) in-flight m3u8 fetches. When hls.js,
# LivePage acquire.refetch, and POST /refresh land at the same instant,
# coalesce into ONE upstream auth call instead of N serialized calls
# that each reset the provider's session-counter decay timer.
_m3u8_inflight: dict[tuple[str, str], asyncio.Task[tuple[str, str, str]]] = {}


def _provider_session_limit_busy(
    upstream_status: int,
    *,
    account_id: str | None = None,
    retry_after_s: float | None = None,
) -> IPTVSlotBusyUpstream:
    """Shape for 403/429/458 from the provider's per-account session cap.

    Almost always self-inflicted (our own retry storm racing the decay
    window) rather than a genuine other-device conflict — surface as a
    timed rate-limit transient so the frontend honors ``retry_after_s``
    instead of hammering at 1s/2s/4s and showing "in use elsewhere".
    """
    if retry_after_s is None:
        grace = (
            slot.projected_session_limit_backoff_s(account_id)
            if account_id
            else slot.PROVIDER_SESSION_DECAY_S
        )
    else:
        grace = retry_after_s
    return IPTVSlotBusyUpstream(
        "Provider is rate-limiting this account — pausing requests so the "
        "session counter can decay. Auto-retry will pick up shortly.",
        details={
            "code": "iptv_slot_busy_upstream",
            "upstream_status": upstream_status,
            "circuit_open": True,
            "retry_after_s": round(grace, 1),
            "reason": "provider_session_limit",
        },
    )


def _get_account_inflight_lock(account_id: str) -> asyncio.Lock:
    """Lazy-allocate the per-account lock with double-checked locking
    to prevent two coroutines from creating separate Lock instances
    for the same new account_id.
    """
    lock = _account_inflight_locks.get(account_id)
    if lock is not None:
        return lock
    with _locks_init_lock:
        lock = _account_inflight_locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            _account_inflight_locks[account_id] = lock
    return lock


def reset_for_tests() -> None:
    """Clear all in-process caches owned by this module. Called from
    test fixtures so cache state doesn't leak across tests.
    """
    _offline_verdict_until.clear()
    _m3u8_inflight.clear()


def _upstream_segment_url(cdn_host: str, path: str) -> str:
    base = cdn_host.rstrip("/")
    normalized = path if path.startswith("/") else f"/{path}"
    return f"{base}{normalized}"


def _resolve_segment_cdn_host(session_id: str, session_cdn_host: str) -> str:
    """Prefer the CDN origin from the session's cached m3u8 URL.

    The session-cache ``cdn_host`` can lag behind the CDN fast-path
    when manifest polls warm the prefetch ring before
    ``_remember_session`` lands, or when a stale session entry
    references an old auth-host edge. Segment fetches must target the
    same CDN that issued the playlist's signed segment paths.
    """
    cached = slot.get_cached_cdn_host(session_id)
    if cached:
        return cached.rstrip("/")
    return session_cdn_host.rstrip("/")


async def _patch_session_cdn_host(session_id: str, cdn_host: str) -> None:
    """Update only ``cdn_host`` on the session cache entry."""
    session = await _lookup_session(session_id)
    if not session:
        return
    session["cdn_host"] = cdn_host.rstrip("/")
    await get_cache().set(
        _session_cache_key(session_id),
        session,
        ttl=_SESSION_TTL_S,
    )


async def _probe_upstream_segment(
    client: httpx.AsyncClient,
    *,
    cdn_host: str,
    body_text: str,
    stream_id: int,
    label: str,
) -> tuple[bool, str]:
    """Range-fetch the first playlist segment to catch false-positive
    acquires: valid-looking m3u8 bodies whose TS segments never arrive
    (offline channel, expired CDN edge, placeholder without markers).
    """
    paths = _SEGMENT_PATH_RE.findall(body_text)
    if not paths:
        return False, "no_segments_in_playlist"
    url = _upstream_segment_url(cdn_host, paths[0])
    try:
        r = await client.get(
            url,
            timeout=_SEGMENT_PROBE_TIMEOUT_S,
            headers={"Accept": "*/*", "Range": _SEGMENT_PROBE_RANGE},
        )
    except httpx.HTTPError as e:
        log.info(
            "iptv_segment_probe_transport_error",
            iptv_stream_id=stream_id,
            label=label,
            error=str(e)[:160],
            error_type=type(e).__name__,
        )
        return False, f"transport_{type(e).__name__}"
    if r.status_code not in (200, 206):
        log.info(
            "iptv_segment_probe_upstream_status",
            iptv_stream_id=stream_id,
            label=label,
            status=r.status_code,
        )
        return False, f"status_{r.status_code}"
    body = r.content
    if len(body) < _MIN_LIVE_SEGMENT_BYTES:
        return False, f"tiny_{len(body)}"
    ctype = r.headers.get("content-type", "").lower()
    if any(t in ctype for t in ("html", "json", "text/")):
        return False, f"ct_{ctype[:40]}"
    if not _has_ts_sync(body):
        return False, "no_ts_sync"
    log.debug(
        "iptv_segment_probe_ok",
        iptv_stream_id=stream_id,
        label=label,
        bytes=len(body),
    )
    return True, "ok"


def _is_valid_m3u8_body(body_text: str) -> bool:
    """True when ``body_text`` is structurally an M3U8 playlist.

    Added 2026-07-19: a CDN edge mid-flap returned HTTP 200 with a
    non-playlist body (HTML error page / empty body). Nothing on the
    ingestion path checked the body shape, so the junk was served to
    the player, cached via ``remember_last_m3u8`` as "last good", and
    then replayed by every stale-serve path — ExoPlayer surfaced
    ``ParserException: Input does not start with the #EXTM3U header``
    in a hard error loop until the session died. One junk 200 poisoned
    the whole recovery chain. Every path that serves or stores a
    playlist body must gate on this first.
    """
    return body_text.lstrip("\ufeff \t\r\n").startswith("#EXTM3U")


def _is_valid_m3u8_bytes(body: bytes) -> bool:
    """Byte-level twin of ``_is_valid_m3u8_body`` for stored playlists."""
    return body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")


def _has_ts_sync(body: bytes) -> bool:
    """True when ``body`` looks like MPEG-TS: a 0x47 sync byte with a
    second sync byte one 188-byte packet later. The old probe check
    (``0x47 in body[:512]``) passed any HTML page containing a capital
    'G' — e.g. nginx's "502 Bad Gateway".
    """
    limit = min(len(body), 188)
    for i in range(limit):
        if body[i] == 0x47:
            if len(body) <= i + 188 or body[i + 188] == 0x47:
                return True
    return False


def _segment_body_is_junk(path: str, body: bytes, content_type: str) -> bool:
    """Detect a 200 segment response whose body is not media.

    Feeding an HTML error page to the Pi 4's hardware H.264 decoder is
    a suspected trigger for the native codec fault (black screen until
    app restart) — junk must be converted to an HTTP error the player
    retries, never streamed as ``video/mp2t``.
    """
    if not body:
        return True
    if path.endswith(".ts"):
        return not _has_ts_sync(body)
    ct = (content_type or "").lower()
    return any(t in ct for t in ("html", "json", "text/"))


def _looks_like_placeholder(body_text: str) -> bool:
    """Detect a provider 'channel offline' placeholder playlist.

    STRONG SIGNALS ONLY — anything else is treated as a valid
    playlist and served. Reverted 2026-06-02 from the wider
    size-based heuristic which produced massive false-positives on
    live channels that legitimately emit short single-segment
    playlists (low-popularity live feeds, channels mid-restart,
    re-encoded streams with long target-durations). The false
    positives misclassified working channels as offline, kicked the
    user to "Channel unavailable" UI on every channel, and broke the
    "streams last hours" invariant the stable backup
    (`TeleFlix copy_bestcopysheeesh`) was running on.

    Strong signals:

    - **`black.ts` segment name** — explicit marker the provider's
      offline playlist names its single placeholder segment.
    - **`#EXT-X-ENDLIST`** — a real LIVE playlist never ends; ENDLIST
      on a live URL means "stream is terminated, nothing live now."

    Anything not matching is served as-is. If a downstream player
    can't actually play the bytes (genuinely-offline channel that
    slips past these markers), the player surfaces its own error and
    LivePage's auto-retry kicks in — the same UX path the stable
    backup relied on.
    """
    if "black.ts" in body_text:
        return True
    if "#EXT-X-ENDLIST" in body_text:
        return True
    return False


# CDN keep-alive recycling defense. The provider's CDN closes idle
# keep-alive TCP connections every ~30-90s. The next request after a
# close fails with httpx's `RemoteProtocolError` ("Server disconnected
# without sending a response.") — a transport-level transient. Without
# retry, the m3u8 endpoint treats this as fatal and releases the slot
# — each re-acquire makes a fresh authenticated upstream call, and
# over a long stream that release/reacquire cycle accumulates phantom
# sessions at the provider, eventually 458'ing the user. One quiet
# retry with a 200ms backoff turns the keep-alive close into an
# invisible reconnect. This is the ONE addition beyond the old stable
# code — narrowly scoped to transport-level exceptions only. HTTP
# status codes (4xx/5xx) are NOT retried; they propagate as in the old
# code so the slot releases cleanly and the player's natural retry
# gets a fresh session.
_TRANSIENT_HTTPX_EXCEPTIONS = (
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
)
# Narrow retry set for the m3u8 auth/CDN path (under tight timeout +
# deadline): retry ONLY the keep-alive RST. A timeout/connect-error
# means the host is dead — rotate, don't burn a second timeout on it.
_M3U8_KEEPALIVE_RETRY_ONLY = (httpx.RemoteProtocolError,)
_M3U8_RETRY_BACKOFF_S = 0.2

_stream_client: httpx.AsyncClient | None = None
_probe_client: httpx.AsyncClient | None = None


def _get_stream_client() -> httpx.AsyncClient:
    """Long-timeout, keep-alive-on httpx client for segment streaming.

    The keep-alive bug (§3.6) is specific to /player_api.php — segment requests at
    the CDN host don't trigger it. Pooling helps segment latency materially.

    Explicit Limits (Bigplans4-era tuning): with 2 TVs leasing distinct
    accounts, both streams flow through the same Pi process. Default
    httpx limits (max_connections=100, max_keepalive_connections=20) are
    technically enough, but explicitly sizing the pool gives the runtime
    fewer reasons to thrash on connection churn under sustained dual-
    stream load. The numbers below assume up to 4 concurrent IPTV
    sessions × ~2 in-flight segment fetches each, with headroom.
    """
    global _stream_client
    if _stream_client is None:
        settings = get_settings()
        _stream_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                settings.http_timeout_s, read=settings.iptv_stream_idle_timeout_s
            ),
            headers={"User-Agent": settings.iptv_user_agent, "Accept-Encoding": "identity"},
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=64,
                max_keepalive_connections=32,
                keepalive_expiry=30.0,
            ),
            http2=False,  # provider doesn't speak h2 reliably; keep h1 explicit
        )
    return _stream_client


def _get_probe_client() -> httpx.AsyncClient:
    """Short-timeout client for status probes. Crucially, **does not follow
    redirects** — the 302 from the auth host is what tells us the channel is
    live, and following it would consume the upstream slot (the CDN counts
    against ``active_cons``, the auth-host 302 does not). Confirmed empirically
    2026-04-28: 5 sequential 302-only probes left ``active_cons`` at 0; a real
    acquire immediately afterwards still worked. See also `iptv_probe`.
    """
    global _probe_client
    if _probe_client is None:
        settings = get_settings()
        _probe_client = httpx.AsyncClient(
            timeout=httpx.Timeout(5.0),
            headers={"User-Agent": settings.iptv_user_agent},
            follow_redirects=False,
        )
    return _probe_client


async def close_stream_clients() -> None:
    """Called from FastAPI lifespan finally-block."""
    global _stream_client, _probe_client
    if _stream_client is not None:
        await _stream_client.aclose()
        _stream_client = None
    if _probe_client is not None:
        await _probe_client.aclose()
        _probe_client = None


# ---------- session cache helpers ----------


def _session_cache_key(session_id: str) -> str:
    return f"iptv:session:{session_id}"


async def _remember_session(
    session_id: str,
    *,
    cdn_host: str,
    stream_id: int,
    account_id: str,
    profile_id: str,
    opened_at: float,
) -> None:
    await get_cache().set(
        _session_cache_key(session_id),
        {
            "cdn_host": cdn_host,
            "stream_id": stream_id,
            "account_id": account_id,
            "profile_id": profile_id,
            "opened_at": opened_at,
        },
        ttl=_SESSION_TTL_S,
    )


async def _lookup_session(session_id: str) -> dict[str, Any] | None:
    return await get_cache().get(_session_cache_key(session_id))


async def _drop_session(session_id: str) -> None:
    await get_cache().delete(_session_cache_key(session_id))


def _on_segment_delivery_failed(session_id: str) -> None:
    """Record that segments for this session's channel are undeliverable.

    Arms the per-stream offline verdict so the next validated acquire
    probes fresh auth instead of looping on the same dead CDN edge.
    """
    bound = slot.lookup(session_id)
    if bound is None:
        return
    slot.clear_cached_cdn_m3u8_url(session_id)
    _record_offline_verdict(bound.stream_id)
    log.warning(
        "iptv_segment_delivery_failed",
        iptv_session_id=session_id[:8],
        iptv_stream_id=bound.stream_id,
        fail_streak=bound.segment_fail_streak,
    )


# ---------- shared: live m3u8 fetch + rewrite ----------


async def _get_with_transient_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    label: str,
    stream_id: int,
    timeout: httpx.Timeout | float | None = None,
    retry_exceptions: tuple[type[httpx.HTTPError], ...] = _TRANSIENT_HTTPX_EXCEPTIONS,
) -> httpx.Response:
    """GET `url` with one transparent retry on ``retry_exceptions``
    (default ``_TRANSIENT_HTTPX_EXCEPTIONS``).

    ⚠ 2026-06-10: the m3u8 auth/CDN callers pass a NARROW
    ``retry_exceptions=(RemoteProtocolError,)``. Reason: those calls run
    under a tight per-host timeout AND a wall-clock deadline. Retrying a
    ConnectTimeout/ReadTimeout/ConnectError there means burning a SECOND
    full timeout on a host we already know is dead — which is exactly
    what blew the fetch deadline after a single slow host and starved
    account rotation (the "stuck on Acquiring slot, no channel plays"
    regression). A dead host should ROTATE immediately, not retry in
    place. Only ``RemoteProtocolError`` (the CDN keep-alive RST) is
    worth an in-place retry: the connection was recycled and a retry
    succeeds instantly on a fresh one.

    Why this exists (and why it's the ONLY thing we kept beyond the
    pre-2026-05-21 stable code): the provider's CDN closes idle
    keep-alive TCP connections every 30-90s during sustained playback.
    The next request after a close fails with `RemoteProtocolError`
    ("Server disconnected without sending a response."). Without
    retry, that surfaces all the way up to the m3u8 endpoint, which
    releases the slot — and each re-acquire makes a fresh authenticated
    upstream call, eventually pushing the provider's per-account session
    counter past its slow decay window and stuck-at-1/1. The
    end-user symptom was 40-min stream collapsing into "subscription in
    use elsewhere" for both profiles.

    One retry with a 200ms backoff handles the CDN's keep-alive
    recycling transparently. Non-transient httpx errors are NOT caught
    — those propagate as the OLD STABLE code propagated them, with
    the slot being released cleanly so the player's natural retry
    path gets a fresh session. We deliberately do NOT retry on HTTP
    status codes (4xx/5xx) — only on the transport-level connection
    failures.
    """
    last_exc: httpx.HTTPError | None = None
    for attempt in (1, 2):
        try:
            if timeout is not None:
                return await client.get(url, timeout=timeout)
            return await client.get(url)
        except retry_exceptions as e:
            last_exc = e
            log.info(
                f"{label}_transient_retry",
                iptv_stream_id=stream_id,
                attempt=attempt,
                error=str(e)[:120],
            )
            if attempt == 1:
                await asyncio.sleep(_M3U8_RETRY_BACKOFF_S)
            continue
    assert last_exc is not None
    raise last_exc


async def _fetch_and_rewrite_m3u8(
    *,
    stream_id: int,
    session_id: str,
    account_id: str,
    is_rotation_attempt: bool = False,
    deadline: float | None = None,
    allow_auth_fallback: bool = True,
    max_auth_hosts: int | None = None,
    max_placeholder_probes: int | None = None,
    validate_segments: bool = False,
) -> tuple[str, str, str]:
    """Acquire upstream playlist, capture redirect host, rewrite segment URLs.

    ``deadline`` is a ``time.monotonic()`` instant past which the host-
    rotation loop stops trying new candidates and surfaces a transient
    (see ``_FETCH_DEADLINE_S``). Threaded from
    ``_fetch_with_optional_rotation`` so the TOTAL wall-clock across the
    initial fetch AND the rotation retry stays bounded — that's what
    prevents the 120-160s acquire hangs that froze the player. ``None``
    means "compute a fresh budget" (direct callers / tests).

    Returns (rewritten_body, content_type, cdn_host). The ``account_id``
    selects which pooled credential set to use upstream — it's the
    account ``slot.acquire`` leased for this session.

    Host-rotation loop: when one host returns a "channel offline" signal
    (200 OK + ``black.ts``/``#EXT-X-ENDLIST`` placeholder, OR a 404/410
    from the auth host), invalidate that host via
    ``failover.invalidate_host`` and retry against the next candidate
    from ``failover.healthy_host``. Only after EVERY configured host
    has been tried (loop bounded by ``len(settings.iptv_hosts_list)``,
    de-duped via ``tried_hosts``) do we raise ``IPTVChannelMissing``.
    Rationale: a single sticky host occasionally enters a
    "serve-placeholders" mode for healthy channels (CDN edge / load-
    balancer hiccup) — without the loop we'd kick the user with a
    definitive "channel unavailable" message on a channel that's
    actually live and would have served fine from any other host.
    Steady-state (first host returns a valid 302) is zero-overhead:
    the loop executes once and returns.

    Other error classes are NOT looped:
      * 403 / 429 / 458 → ``IPTVSlotBusyUpstream`` immediately (account-
        level rate-limit; trying another host on the same account would
        hit the same counter).
      * 5xx → invalidate host AND raise ``HTTPException(502)``; the
        next refresh from the player will naturally pick a different
        host (via the now-invalidated cache).
      * Transport errors → ``HTTPException(502)``; caller serves stale
        m3u8 from cache and holds the slot.

    Raises HTTPException for bad upstream responses; raises IPTV* errors via
    failover.healthy_host on host issues.
    """
    if deadline is None:
        deadline = time.monotonic() + _FETCH_DEADLINE_S
    settings = get_settings()
    account = find_account(settings.accounts, account_id)
    if account is None:
        # Should never happen — slot.acquire returned this id from the
        # same accounts list. Defense-in-depth in case of a hot reconfig.
        raise HTTPException(status_code=500, detail=f"unknown account_id {account_id!r}")

    # Host-pool global backoff: if a very recent fetch found EVERY host
    # transient-dead, don't re-probe all of them again right now — that
    # re-hammering (8 concurrent player refreshes each re-trying 4 dead
    # hosts) is a primary driver of the provider 458 storm the user
    # asked us to lessen. Short cooldown so recovery stays fast; the
    # first success clears it. Rotation attempts skip this gate — by
    # then we're already committed to this request and a different
    # account may route to a healthy edge.
    if not is_rotation_attempt:
        cooling = failover.all_hosts_cooling()
        if cooling > 0.0:
            log.info(
                "iptv_m3u8_all_hosts_cooling_short_circuit",
                iptv_stream_id=stream_id,
                remaining_s=round(cooling, 1),
            )
            raise IPTVSlotBusyUpstream(
                "Every provider host briefly failed; backing off so they can "
                "recover. Auto-retry will pick up shortly.",
                details={
                    "code": "iptv_slot_busy_upstream",
                    "upstream_status": 502,
                    "circuit_open": True,
                    "retry_after_s": round(cooling + 2.0, 1),
                    "reason": "all_hosts_cooling",
                },
            )

    # Extended cooldown gate: after ANY recent 403/429/458 on this
    # account (not only 3-strike strict circuit-open), don't pile
    # another auth call on top of the storm. Each call resets the
    # provider's session-counter decay clock — the root cause of the
    # "sub is in use elsewhere" cascade when the frontend retries at
    # 1s/2s/4s. Short-circuit with circuit_open + retry_after_s so
    # LivePage waits out the decay window instead of re-hammering.
    is_cooling, retry_after_s = slot.is_account_rate_limited(account_id)
    if is_cooling:
        log.info(
            "iptv_m3u8_circuit_short_circuit",
            iptv_stream_id=stream_id,
            iptv_account_id=account_id,
            retry_after_s=round(retry_after_s, 1),
        )
        raise _provider_session_limit_busy(
            458, account_id=account_id, retry_after_s=max(retry_after_s, 1.0)
        )

    # Track whether this call's outcome counts toward the circuit's
    # consecutive-458 counter. Set True only inside the explicit
    # 403/429/458 branch; every other exit path (success, transport
    # error, CDN error, channel-missing, unexpected status) resets
    # the counter via the finally block below. Keeping the counter
    # "consecutive 458s only" means a single transient blip can't
    # tip us toward an open circuit, and any real recovery (one good
    # 302) immediately clears the slate.
    # Serialize provider auth calls per-account. Two coroutines racing
    # to fetch m3u8 on the same account would otherwise fire two
    # concurrent auth calls; provider's max_connections=1 surfaces the
    # second as 458. The lock is held across the auth+CDN fetch
    # (~100-400ms) so even with N parallel callers we present N
    # serialized requests to the provider — counter goes 0→1→0→1→0
    # instead of 0→2 (458). Different accounts have separate locks so
    # the bound account and any background prewarm on the OTHER
    # account can fetch in parallel without blocking each other.
    account_lock = _get_account_inflight_lock(account_id)
    async with account_lock:
        inflight_key = (session_id, account_id)
        existing = _m3u8_inflight.get(inflight_key)
        if existing is not None and not existing.done():
            return await existing
        task = asyncio.create_task(
            _fetch_and_rewrite_m3u8_inner(
                stream_id=stream_id,
                session_id=session_id,
                account_id=account_id,
                account=account,
                is_rotation_attempt=is_rotation_attempt,
                deadline=deadline,
                allow_auth_fallback=allow_auth_fallback,
                max_auth_hosts=max_auth_hosts,
                max_placeholder_probes=max_placeholder_probes,
                validate_segments=validate_segments,
            )
        )
        _m3u8_inflight[inflight_key] = task
        try:
            return await task
        finally:
            if _m3u8_inflight.get(inflight_key) is task:
                _m3u8_inflight.pop(inflight_key, None)


async def _fetch_and_rewrite_m3u8_inner(
    *,
    stream_id: int,
    session_id: str,
    account_id: str,
    account: Any,
    is_rotation_attempt: bool,
    deadline: float,
    allow_auth_fallback: bool = True,
    max_auth_hosts: int | None = None,
    max_placeholder_probes: int | None = None,
    validate_segments: bool = False,
) -> tuple[str, str, str]:
    """Inner body of `_fetch_and_rewrite_m3u8` — extracted so the
    per-account in-flight lock wraps it cleanly. All upstream provider
    I/O happens here. Caller is responsible for the lock. ``deadline``
    is the ``time.monotonic()`` wall-clock ceiling for the host loop.
    """
    settings = get_settings()
    saw_provider_458 = False
    noted_placeholder_pressure = False
    # Snapshot whether this session is tracked in the slot pool at the
    # start. The orphan-abort below fires only on a True→gone TRANSITION
    # (the session existed and was then evicted mid-fetch by a channel
    # switch). Direct callers/tests that exercise the host loop without
    # seeding a slot start False here and are never spuriously aborted.
    session_was_active = slot.lookup(session_id) is not None
    any_host_transient_error = False
    try:
        client = _get_stream_client()

        # CDN URL CACHE FAST-PATH (added 2026-06-02): if we have a
        # cached CDN m3u8 URL on this session (set after a prior
        # successful auth+302→CDN fetch), fetch from it DIRECTLY,
        # skipping the auth host call entirely. Runs BEFORE
        # ``healthy_host`` so ExoPlayer manifest polls never probe the
        # provider when a cached CDN URL exists.
        #
        # Segment validation is intentionally NOT run here — it added
        # up to 8s per HLS poll (v58 regression) and blew the acquire
        # deadline before any auth host was tried (hosts_tried=0 →
        # 30s "provider syncing" lockout). Validation runs only on the
        # initial GET /stream/live acquire path after a fresh auth.
        #
        # When ``validate_segments`` is True (acquire / re-acquire),
        # skip the CDN cache — otherwise a dead CDN edge keeps
        # returning 200 m3u8 while TS segments never arrive (black
        # screen + infinite Reconnecting loop on the Pi).
        #
        # Also skip after any segment delivery failure on this session —
        # refresh/re-acquire must re-auth, not trust the poisoned CDN URL.
        if (
            not is_rotation_attempt
            and not validate_segments
            and not slot.should_skip_cached_cdn(session_id)
        ):
            cached_cdn_m3u8_url = slot.get_cached_cdn_m3u8_url(session_id)
            if cached_cdn_m3u8_url:
                if session_was_active and slot.lookup(session_id) is None:
                    log.info(
                        "iptv_m3u8_cached_cdn_orphan_abort",
                        iptv_session_id=session_id[:8],
                        iptv_stream_id=stream_id,
                    )
                    any_host_transient_error = True
                else:
                    try:
                        cached_resp = await _get_with_transient_retry(
                            client,
                            cached_cdn_m3u8_url,
                            label="iptv_m3u8_cached_cdn",
                            stream_id=stream_id,
                            timeout=_M3U8_AUTH_HTTPX_TIMEOUT,
                            retry_exceptions=_M3U8_KEEPALIVE_RETRY_ONLY,
                        )
                    except httpx.HTTPError as e:
                        # Transport-level error on the cached CDN URL.
                        log.info(
                            "iptv_m3u8_cached_cdn_transport_error",
                            iptv_session_id=session_id[:8],
                            iptv_stream_id=stream_id,
                            error=str(e)[:160],
                        )
                        if not allow_auth_fallback:
                            raise _cdn_refresh_deferred_busy(upstream_status=502) from e
                        slot.clear_cached_cdn_m3u8_url(session_id)
                    else:
                        if cached_resp.status_code == 200:
                            cached_body_text = cached_resp.text
                            if not _is_valid_m3u8_body(cached_body_text):
                                # 200 with a non-playlist body (HTML error
                                # page / empty). Treat exactly like a non-200:
                                # the cached CDN edge is sick — never serve or
                                # cache the junk. See _is_valid_m3u8_body.
                                log.warning(
                                    "iptv_m3u8_cached_cdn_invalid_body",
                                    iptv_session_id=session_id[:8],
                                    iptv_stream_id=stream_id,
                                    bytes=len(cached_body_text),
                                    content_type=cached_resp.headers.get(
                                        "content-type", ""
                                    )[:60],
                                )
                                if not allow_auth_fallback:
                                    raise _cdn_refresh_deferred_busy(upstream_status=502)
                                slot.clear_cached_cdn_m3u8_url(session_id)
                            elif not _looks_like_placeholder(cached_body_text):
                                from urllib.parse import urlsplit

                                parsed_cached = urlsplit(cached_cdn_m3u8_url)
                                cached_cdn_host = f"{parsed_cached.scheme}://{parsed_cached.netloc}"
                                cached_rewritten = _SEGMENT_PATH_RE.sub(
                                    lambda m: f"/iptv/stream/segment/{session_id}{m.group(1)}",
                                    cached_body_text,
                                )
                                cached_ct = cached_resp.headers.get(
                                    "content-type", "application/vnd.apple.mpegurl"
                                )
                                log.info(
                                    "iptv_m3u8_cached_cdn_hit",
                                    iptv_session_id=session_id[:8],
                                    iptv_stream_id=stream_id,
                                    cdn_host=cached_cdn_host,
                                )
                                slot.touch(session_id)
                                await _patch_session_cdn_host(session_id, cached_cdn_host)
                                upcoming_paths = _SEGMENT_PATH_RE.findall(cached_body_text)
                                if upcoming_paths:
                                    prefetcher = await iptv_prefetch.get_or_create_prefetcher(
                                        session_id, cached_cdn_host
                                    )
                                    prefetcher.schedule_prefetch(
                                        upcoming_paths, _get_stream_client()
                                    )
                                return cached_rewritten, cached_ct, cached_cdn_host
                            else:
                                log.info(
                                    "iptv_m3u8_cached_cdn_now_placeholder",
                                    iptv_session_id=session_id[:8],
                                    iptv_stream_id=stream_id,
                                )
                                if not allow_auth_fallback:
                                    busy = _busy_if_recently_streaming(
                                        stream_id=stream_id, session_id=session_id
                                    )
                                    if busy is not None:
                                        raise busy
                                    raise _cdn_refresh_deferred_busy(upstream_status=458)
                                slot.clear_cached_cdn_m3u8_url(session_id)
                        else:
                            log.info(
                                "iptv_m3u8_cached_cdn_invalidated",
                                iptv_session_id=session_id[:8],
                                iptv_stream_id=stream_id,
                                status=cached_resp.status_code,
                            )
                            if not allow_auth_fallback:
                                raise _cdn_refresh_deferred_busy(
                                    upstream_status=cached_resp.status_code
                                )
                            slot.clear_cached_cdn_m3u8_url(session_id)

        if not allow_auth_fallback:
            # Player poll path exhausted CDN cache with no fresh body.
            raise _cdn_refresh_deferred_busy(upstream_status=502)

        # Build the host candidate list for THIS request.
        #
        # First candidate: whatever ``healthy_host`` picks — respects the
        # 6-hour cache + sticky-skip + probe semantics, so steady-state
        # (healthy first host) is a zero-overhead one-iteration loop.
        #
        # Remaining candidates: every other configured host in env order,
        # regardless of sticky-skip state.
        #
        # Why ignore sticky-skip past the first host: the rotation loop
        # only runs when we got placeholder/404 — i.e., we're already
        # in "host quality unknown" recovery mode. If a prior burst
        # invalidated every host (observed 2026-05-25 ~03:35 UTC), the
        # 90s skip window left ``healthy_host`` only able to return the
        # same fallback-to-skipped host on every call. The loop saw it
        # in ``tried_hosts`` after one iteration and raised
        # ``IPTVChannelMissing`` despite hosts B/C/D never being asked.
        # Three other healthy hosts would have served the channel fine
        # — we just never checked them because they were "skipped" from
        # earlier failures.
        #
        # Iterating all configured hosts here is bounded (≤4 calls) and
        # only happens when we're already failing — the cost of a false
        # IPTV_CHANNEL_MISSING far outweighs the ~0.8-2s worst-case
        # latency of trying every host before surfacing the error.
        hosts_list = list(settings.iptv_hosts_list)
        host_candidates: list[str] = []
        first_host = await healthy_host(client, settings=settings)
        host_candidates.append(first_host)
        for h in hosts_list:
            if h != first_host and h not in host_candidates:
                host_candidates.append(h)
        tried_hosts: set[str] = set()
        # Track whether the loop hit any host-level transient (5xx or
        # transport error) vs all-placeholder. Loop-exhaustion behavior
        # differs: all-placeholder → channel really is offline
        # (IPTVChannelMissing). Any-transient → hosts are flapping but
        # the channel exists; surface as IPTVSlotBusyUpstream so the
        # frontend shows a Reconnecting countdown (recoverable) instead
        # of an "Channel offline" hard error.
        # Placeholder probe cap — only set on initial acquire
        # (``max_placeholder_probes=1``). Mid-stream refresh keeps
        # rotating through hosts to distinguish real offline from CDN
        # edge glitches.
        placeholder_hosts_seen = 0

        for attempt_idx, host in enumerate(host_candidates):
            if host in tried_hosts:
                continue
            if max_auth_hosts is not None and len(tried_hosts) >= max_auth_hosts:
                break

            # Latency-budget gate. Stop opening NEW host attempts once
            # the wall-clock deadline passes — a dead host behind nginx
            # takes ~10s to 502, and unbounded iteration over 4 hosts ×
            # 2 accounts is exactly what produced the 120-160s acquire
            # hangs that froze the player. Treat as a transient (hosts
            # are flapping) so the stale-serve / circuit-open auto-retry
            # path takes over instead of a hard "channel offline".
            if time.monotonic() >= deadline:
                log.warning(
                    "iptv_m3u8_fetch_deadline_exceeded",
                    iptv_stream_id=stream_id,
                    iptv_session_id=session_id[:8],
                    hosts_tried=len(tried_hosts),
                    is_rotation_attempt=is_rotation_attempt,
                )
                any_host_transient_error = True
                break

            # Orphan-abort. If the session was preempted (channel switch
            # / explicit release) while this fetch was in flight, the
            # user has moved on — stop hammering the provider under a
            # dead session. This is the zombie-session amplifier behind
            # the 2026-06-10 458 storm: 5 overlapping sessions on one
            # profile, each still running its multi-host loop long after
            # the user switched channels. `slot.lookup` returns None the
            # instant `_evict` removed it from the pool.
            if session_was_active and slot.lookup(session_id) is None:
                log.info(
                    "iptv_m3u8_fetch_orphaned_abort",
                    iptv_stream_id=stream_id,
                    iptv_session_id=session_id[:8],
                    hosts_tried=len(tried_hosts),
                )
                any_host_transient_error = True
                break

            tried_hosts.add(host)

            # Reset per-iteration: 302→CDN path sets this to the
            # location URL; direct-200 explicitly sets None. Used at
            # success-return to write the per-session CDN URL cache.
            _cdn_url_to_cache: str | None = None

            upstream = (
                f"{host.rstrip('/')}/live/{account.username}/{account.password}/{stream_id}.m3u8"
            )
            slot.record_auth_attempt(account_id)

            try:
                r = await _get_with_transient_retry(
                    client,
                    upstream,
                    label="iptv_m3u8_upstream",
                    stream_id=stream_id,
                    timeout=_M3U8_AUTH_HTTPX_TIMEOUT,
                    retry_exceptions=_M3U8_KEEPALIVE_RETRY_ONLY,
                )
            except httpx.HTTPError as e:
                # Transport-level error on this host (DNS / connect / TLS /
                # the inner retry exhausted on keep-alive RST). Invalidate
                # the host and rotate — another host may be healthy. Only
                # if every host transport-fails will the loop exhaust and
                # surface as IPTVSlotBusyUpstream (visible "Reconnecting"
                # countdown), never a raw 502 to the player.
                log.warning(
                    "iptv_m3u8_fetch_error_rotating_host",
                    iptv_host=host,
                    iptv_stream_id=stream_id,
                    attempt=attempt_idx + 1,
                    error=str(e),
                )
                await invalidate_host(host)
                any_host_transient_error = True
                continue

            # Provider behavior is one of three:
            #   1. 302 with Location header → live channel, follow to CDN host (common path)
            #   2. 200 with a "black.ts" / single-segment ENDLIST playlist → THIS HOST
            #      reports the channel offline. Rotate to the next host before
            #      trusting the verdict — a single host CDN-edge glitch must not
            #      kick the user when 3 other hosts may report the channel live.
            #   3. 200 with a real live playlist (segments absolute or relative to auth host)
            #      — observed rarely. Fall through and rewrite as best we can.
            if r.status_code == 302:
                location = r.headers.get("location")
                if not location:
                    # Malformed redirect from this auth host. Rotate to
                    # the next host rather than escape as 502 — other
                    # hosts may emit valid redirects for the same stream.
                    log.warning(
                        "iptv_m3u8_bad_redirect_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        reason="missing_location",
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                parsed = urlparse(location)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    log.warning(
                        "iptv_m3u8_bad_redirect_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        reason="bad_redirect_url",
                        location=location,
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                cdn_host = f"{parsed.scheme}://{parsed.netloc}"
                try:
                    body_resp = await _get_with_transient_retry(
                        client,
                        location,
                        label="iptv_m3u8_cdn",
                        stream_id=stream_id,
                        timeout=_M3U8_AUTH_HTTPX_TIMEOUT,
                        retry_exceptions=_M3U8_KEEPALIVE_RETRY_ONLY,
                    )
                except httpx.HTTPError as e:
                    # CDN reachable-failure on this host's CDN edge.
                    # Invalidate the auth host (its CDN attachment is
                    # sick) and rotate — other auth hosts attach to
                    # different CDN edges and may be fine.
                    log.warning(
                        "iptv_m3u8_cdn_fetch_error_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        error=str(e),
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                if body_resp.status_code != 200:
                    # CDN returned non-200 for this host's edge.
                    # Invalidate + rotate. Other CDN edges (via other
                    # auth hosts) may serve the same stream cleanly.
                    log.warning(
                        "iptv_m3u8_cdn_status_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        status=body_resp.status_code,
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                body_text = body_resp.text
                if not _is_valid_m3u8_body(body_text):
                    # 200 from the CDN edge with a non-playlist body
                    # (HTML error page / empty). Same disposition as a
                    # CDN 5xx: this host's edge is sick — invalidate and
                    # rotate. MUST run before any serve/cache/remember;
                    # see _is_valid_m3u8_body for the 2026-07-19 poison
                    # chain this prevents.
                    log.warning(
                        "iptv_m3u8_invalid_body_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        bytes=len(body_text),
                        content_type=body_resp.headers.get("content-type", "")[:60],
                        source="cdn",
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                # Placeholder check on the CDN-fetched body. PREVIOUSLY
                # only the 200-direct branch below ran this — meaning
                # the common 302→CDN path served a placeholder straight
                # through, caching it as "last good m3u8" and feeding
                # the player a single-segment loop with no Reconnecting
                # UI. See `_looks_like_placeholder` docstring for the
                # 2026-06-01 observation that motivated the fix.
                if _looks_like_placeholder(body_text):
                    log.warning(
                        "iptv_m3u8_placeholder_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        bytes=len(body_text),
                        source="cdn",
                    )
                    placeholder_hosts_seen += 1
                    if (
                        max_placeholder_probes is not None
                        and placeholder_hosts_seen >= max_placeholder_probes
                    ):
                        break
                    continue
                ct = body_resp.headers.get("content-type", "application/vnd.apple.mpegurl")
                # Successful 302 → CDN fetch. Save the FULL CDN URL
                # (including the provider-signed token in the path/
                # query) so subsequent m3u8 refreshes for this session
                # can skip the auth-host round-trip and fetch directly
                # from the CDN. The cache fast-path at the top of this
                # loop reads this value. See `slot.set_cached_cdn_m3u8_url`
                # for the rate-limit rationale.
                _cdn_url_to_cache: str | None = location
            elif r.status_code == 200:
                # Detect provider's "channel offline" placeholder on the
                # direct-200 path. See `_looks_like_placeholder` for the
                # full marker set (legacy `black.ts` / `#EXT-X-ENDLIST`
                # plus size-based catches for placeholders that lack
                # either marker).
                body_text = r.text
                if not _is_valid_m3u8_body(body_text):
                    # 200 from the auth host with a non-playlist body.
                    # Sick host — invalidate and rotate (mirrors the
                    # 302→CDN invalid-body branch above).
                    log.warning(
                        "iptv_m3u8_invalid_body_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        bytes=len(body_text),
                        content_type=r.headers.get("content-type", "")[:60],
                        source="direct",
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                if _looks_like_placeholder(body_text):
                    log.warning(
                        "iptv_m3u8_placeholder_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        bytes=len(body_text),
                        source="direct",
                    )
                    placeholder_hosts_seen += 1
                    if (
                        max_placeholder_probes is not None
                        and placeholder_hosts_seen >= max_placeholder_probes
                    ):
                        break
                    continue
                # Direct-200 live case (rare). Use the auth host as the segment base.
                cdn_host = f"http://{urlparse(upstream).netloc}"
                ct = r.headers.get("content-type", "application/vnd.apple.mpegurl")
                # Direct-200 means the auth-host URL itself returns the
                # m3u8 — i.e., the same URL contains the credentials.
                # We CAN cache it, but every refresh through it would
                # carry credentials. Don't cache; let the normal flow
                # handle this rare path.
                _cdn_url_to_cache = None
            else:
                log.warning(
                    "iptv_m3u8_unexpected_status",
                    iptv_stream_id=stream_id,
                    status=r.status_code,
                )
                if r.status_code in (404, 410):
                    log.warning(
                        "iptv_m3u8_404_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        upstream_status=r.status_code,
                    )
                    continue
                if r.status_code in (429, 458):
                    # GROUND-UP CLASSIFICATION (2026-07-16 rebuild).
                    # 458 (and 429) is the ONLY reliable account-wide
                    # "connection limit exceeded" signal on this Xtream
                    # panel. Verified against the provider: with
                    # active_cons=0 a live channel 302s and a dead one
                    # returns placeholder(200)+geo-403 — NEITHER of which
                    # means the account is limited. So ONLY here do we
                    # arm the account cooldown and stop the walk (more
                    # hosts on the same account would just 458 again).
                    log.warning(
                        "iptv_m3u8_account_limit_458",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        upstream_status=r.status_code,
                        hosts_tried=len(tried_hosts),
                    )
                    slot.report_upstream_458(account_id)
                    saw_provider_458 = True
                    raise _provider_session_limit_busy(r.status_code, account_id=account_id)
                if r.status_code == 403:
                    # Per-host geo rejection — NOT an account signal on
                    # this panel (es/gr/it hosts 403 channels they don't
                    # carry while line/vpn 302 the same stream). Treat
                    # exactly like a placeholder: rotate to the next host,
                    # never arm account cooldown. If every host ends up
                    # 403/placeholder the exhaustion path raises a
                    # channel-specific "offline", leaving other channels
                    # (and the account) completely unaffected.
                    log.warning(
                        "iptv_m3u8_host_403_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                    )
                    # Un-stick the 6h healthy-host cache if IT was the
                    # 403 host — no sticky-skip (per-channel geo 403s
                    # stay harmless), just force a re-probe next fetch.
                    await failover.demote_healthy_host(host)
                    placeholder_hosts_seen += 1
                    continue
                if r.status_code >= 500:
                    # 5xx from the auth host is "this host's backend is
                    # sick" — most often a transient nginx-tier failure
                    # during a provider load-balancer hiccup, observed
                    # empirically to last ~3-15 min then resolve.
                    # Invalidate AND rotate IN THIS REQUEST. PRIOR BUG
                    # (2026-06-01 21:13 stream 552874): we invalidated
                    # then raised HTTPException(502), bailing out of the
                    # rotation loop. So even though the loop had 4 host
                    # candidates, a 5xx from candidate #3 killed the
                    # request before candidate #4 was tried. Subsequent
                    # m3u8 refreshes hit the same cascade — same host
                    # picked first, same loop bail at candidate #3 —
                    # surfacing a continuous 502 stream to the player
                    # even when host #4 would have served fine. The
                    # rotation is bounded (≤4 hosts) and the right
                    # answer to "this host is sick" is "try the next
                    # one", not "raise to the player."
                    log.warning(
                        "iptv_m3u8_5xx_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        upstream_status=r.status_code,
                    )
                    await invalidate_host(host)
                    any_host_transient_error = True
                    continue
                # Any OTHER unexpected status (e.g. 100/101/3xx-non-302).
                # Not in our normal vocabulary — log as a 502-ish exit.
                raise HTTPException(status_code=502, detail=f"upstream returned {r.status_code}")

            # Successful host (302 → CDN, or direct-200 live). Rewrite the
            # segment URLs and return — break out of the rotation loop.
            if validate_segments:
                probe_ok, probe_reason = await _probe_upstream_segment(
                    client,
                    cdn_host=cdn_host,
                    body_text=body_text,
                    stream_id=stream_id,
                    label=f"auth_host_{attempt_idx + 1}",
                )
                if not probe_ok:
                    log.warning(
                        "iptv_segment_probe_failed_rotating_host",
                        iptv_host=host,
                        iptv_stream_id=stream_id,
                        attempt=attempt_idx + 1,
                        reason=probe_reason,
                    )
                    placeholder_hosts_seen += 1
                    if (
                        max_placeholder_probes is not None
                        and placeholder_hosts_seen >= max_placeholder_probes
                    ):
                        break
                    continue

            rewritten = _SEGMENT_PATH_RE.sub(
                lambda m: f"/iptv/stream/segment/{session_id}{m.group(1)}",
                body_text,
            )

            # Pre-fetch ring (Bigplans4-followup, hls-buffer pattern). Walk the
            # parsed segment paths and warm the next N un-cached entries in the
            # background. Non-blocking: schedules a task and returns. The
            # response goes back to the player while pre-fetching is in flight.
            upcoming_paths = _SEGMENT_PATH_RE.findall(body_text)
            if upcoming_paths:
                prefetcher = await iptv_prefetch.get_or_create_prefetcher(session_id, cdn_host)
                prefetcher.schedule_prefetch(upcoming_paths, _get_stream_client())

            # Cache the CDN URL (with signed token) on the session
            # IF this was a 302→CDN fetch. Skipped for rotation
            # attempts (different account; their cache lives on
            # their own session bind). Skipped for direct-200 (no
            # separate CDN URL to cache).
            if not is_rotation_attempt and _cdn_url_to_cache:
                slot.set_cached_cdn_m3u8_url(session_id, _cdn_url_to_cache)

            # A host served cleanly — the pool is healthy again. Drop any
            # all-hosts-down backoff so other sessions resume immediately.
            failover.clear_all_hosts_down()
            slot.clear_segment_fail_streak(session_id)
            return rewritten, ct, cdn_host

        # Loop exhausted — every host we tried either returned
        # placeholder/404 OR errored at the transport / 5xx / CDN
        # level. Disposition depends on which one:
        #
        # • Any-transient (at least one 5xx / transport / bad-CDN /
        #   bad-redirect during the loop): hosts are flapping but the
        #   channel itself isn't necessarily offline — most often a
        #   provider load-balancer hiccup that resolves in ~30s.
        #   Surface as IPTVSlotBusyUpstream with `circuit_open=true`
        #   so the frontend renders the friendly Reconnecting
        #   countdown instead of a raw 502. The retry window
        #   (`retry_after_s`) matches the host sticky-skip TTL
        #   ceiling — by then at least one host is eligible again.
        #
        # • All-placeholder (no transients): every host genuinely
        #   reports the channel offline. THIS is when it's safe to
        #   raise IPTVChannelMissing (the user-facing "Channel
        #   offline" hard error + offline flag in the rail).
        # Exhaustion: either a transport/5xx flap, or every host said
        # placeholder/403/404 (channel off-air on this account). 458/429
        # never reach here — they abort the walk and arm account cooldown
        # inline. 403 counts as placeholder here (per-host geo reject),
        # so an all-403/placeholder channel raises a channel-specific
        # "offline" WITHOUT touching the account.
        if any_host_transient_error:
            log.warning(
                "iptv_m3u8_all_hosts_transient_exhausted",
                iptv_stream_id=stream_id,
                hosts_tried=len(tried_hosts),
                placeholder_hosts_seen=placeholder_hosts_seen,
            )
            if len(tried_hosts) >= len(host_candidates):
                failover.note_all_hosts_down()
            retry_after_s = 5.0 if len(tried_hosts) == 0 else 30.0
            transient_reason = (
                "fetch_deadline_exhausted" if len(tried_hosts) == 0 else "all_hosts_transient"
            )
            raise IPTVSlotBusyUpstream(
                "Every provider host is briefly returning an error — most "
                "often a provider load-balancer hiccup that resolves within "
                "a minute. Auto-retry will pick up shortly.",
                details={
                    "code": "iptv_slot_busy_upstream",
                    "upstream_status": 502,
                    "circuit_open": True,
                    "retry_after_s": retry_after_s,
                    "reason": transient_reason,
                },
            )
        raise IPTVChannelMissing(
            "This channel is currently offline (every configured provider host "
            "returned a placeholder feed or a 404 for this stream).",
            details={
                "iptv_stream_id": stream_id,
                "reason": "all_hosts_offline",
                "hosts_tried": len(tried_hosts),
            },
        )
    finally:
        # Report this call's outcome to the circuit breaker. The 458
        # branch above sets `saw_provider_458 = True`; every other
        # exit path (success, transport error, CDN error, channel-
        # missing, unexpected status) leaves it False — those paths
        # all count as "non-458" and reset the consecutive counter.
        #
        # Orphan-call carve-out: if the session was preempted by a
        # channel switch / explicit release WHILE this fetch was in
        # flight, the result is meaningless — the user has already
        # moved on. Counting an orphaned 458 toward the circuit
        # would unfairly open it on the user's own rapid channel-
        # switching (the provider commonly 458s the briefly-overlapping
        # second auth call from the new session before the old's
        # session-counter decay completes). We detect orphans by
        # checking whether the local slot pool still tracks this
        # session_id — `_evict` removes it from `_active` synchronously
        # at preempt time, so `slot.lookup` returns None for the
        # orphan case.
        session_still_active = slot.lookup(session_id) is not None
        if saw_provider_458:
            # ROTATION-ATTEMPT CARVE-OUT (preserves the fallback's
            # circuit-closed state). When this call is a rotation
            # retry on the FALLBACK account (i.e., the bound account
            # already 458'd and we're trying the other one) and the
            # fallback ALSO 458s, do NOT count that 458 toward the
            # fallback's per-account circuit.
            #
            # Why: rotation 458s are typically caused by the
            # provider's transient affecting BOTH accounts (e.g. a
            # CDN cluster hiccup, or the provider's per-account
            # session counter still decaying from a prior fast
            # release). The fallback wasn't actually being used for a
            # stream — it was just being asked "can you take over?"
            # Counting these towards its circuit lets a few rotation
            # attempts within ~30s open the fallback's circuit (3
            # consecutive 458s → circuit opens), which then leaves
            # the user with NO viable account for the next 30 seconds
            # even though the fallback never actually streamed.
            #
            # Observed 2026-05-29 00:24 UTC: stream 552939 was
            # streaming on backup; backup hit a transient burst that
            # triggered rotation attempts to primary; each rotation
            # attempt 458'd; primary's circuit opened ~25s before the
            # user-visible channel-offline error fired; rotation was
            # then blocked even though it should have been the
            # recovery path. The bound account's 458s still count
            # toward its OWN circuit (that's the original protective
            # mechanism — we want to stop hammering an actively-
            # rate-limited account so its decay counter can run).
            if is_rotation_attempt:
                # Don't count toward the strict 3-strike circuit
                # (preserves the fallback's circuit-closed state so
                # back-to-back rotation pokes during a provider
                # transient don't quarantine the fallback for 30s),
                # BUT still record last_458_at so the extended
                # `is_account_in_cooldown` check correctly reports the
                # fallback as cooling for the post-458 grace window.
                # Without this, a rotation 458 followed seconds later
                # by a channel-missing on the other account would let
                # IPTV_CHANNEL_MISSING propagate raw (the strict
                # circuit-open check returned False, but the fallback
                # was clearly still unhealthy — observed 2026-05-30
                # 19:00 UTC).
                log.info(
                    "iptv_m3u8_rotation_attempt_458_marked_cooling",
                    iptv_stream_id=stream_id,
                    iptv_account_id=account_id,
                    iptv_session_id=session_id[:8],
                )
                slot.report_upstream_458(account_id, count_toward_circuit=False)
            elif session_still_active:
                slot.report_upstream_458(account_id)
            else:
                log.info(
                    "iptv_m3u8_orphan_458_ignored",
                    iptv_stream_id=stream_id,
                    iptv_account_id=account_id,
                    iptv_session_id=session_id[:8],
                )
        else:
            # Non-458 outcomes: report OK regardless of orphan state.
            # A successful 302 in flight when preempted is fine signal
            # — provider is healthy; the new session will benefit
            # from the reset counter on its first call. This applies
            # to rotation attempts too — a rotation that SUCCEEDS is
            # the strongest possible healthy signal for the fallback
            # account and should reset any stale counter.
            # Placeholder session-pressure is NOT a healthy signal —
            # preserve the quiet window instead of clearing it.
            if not noted_placeholder_pressure:
                slot.report_upstream_ok(account_id)


def _channel_missing_or_cooling_down(
    *,
    stream_id: int,
    session_id: str,
    current_account_id: str,
    original: "IPTVChannelMissing",
) -> "IPTVSlotBusyUpstream | IPTVChannelMissing":
    """Return the exception to raise after a channel-missing exhaustion.

    If any OTHER configured account has a circuit currently open, the
    "channel offline" verdict isn't trustworthy — the fallback account
    just hasn't had a chance to vote because it's cooling down from a
    recent 458 burst. Returns an ``IPTVSlotBusyUpstream`` shaped like
    the standard circuit-open shape (``circuit_open=True``,
    ``retry_after_s=<cooldown_remaining + 2>``) so the frontend's
    existing circuit-open auto-retry path kicks in.

    If no other account exists or all others are fully closed, returns
    the original ``IPTVChannelMissing`` for normal "channel offline"
    UI handling.

    This is the shared helper used by both the
    ``except IPTVChannelMissing`` direct path AND the
    ``except IPTVSlotBusyUpstream`` → rotation → channel-missing path
    in ``_fetch_with_optional_rotation``. The latter case was the
    2026-05-30 00:20 UTC bug: backup 458 → rotated to primary →
    primary all_hosts_offline → IPTV_CHANNEL_MISSING escaped to the
    frontend as a non-retryable error, killing the auto-retry chain
    even though backup's circuit was just opening and would have
    cleared in ~28s.
    """
    settings = get_settings()
    bound_now = slot.lookup(session_id)
    actual_current = bound_now.account_id if bound_now is not None else current_account_id
    max_retry_after = 0.0
    any_other_account_exists = False
    for cand in settings.accounts:
        if cand.id == actual_current:
            continue
        any_other_account_exists = True
        # EXTENDED check (circuit-open OR recent-458 within grace).
        # A single 458 within the grace window is enough to know the
        # account is currently unhealthy — even before the strict
        # 3-strike circuit trips. This is the load-bearing change
        # for the 2026-05-30 19:00 UTC failure where backup had only
        # 1 458 (not 3), strict check returned False, and the user
        # saw IPTV_CHANNEL_MISSING propagate instead of a transient.
        is_cooling, remaining_s = slot.is_account_in_cooldown(cand.id)
        if is_cooling and remaining_s > max_retry_after:
            max_retry_after = remaining_s
    if any_other_account_exists and max_retry_after > 0.0:
        log.info(
            "iptv_m3u8_recovery_fallback_cooling_down",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            current_account_id=actual_current,
            retry_after_s=round(max_retry_after, 1),
        )
        return IPTVSlotBusyUpstream(
            "This channel briefly returned an offline placeholder on the "
            "current account; the fallback account is cooling down from a "
            "recent rate-limit. Auto-retry will pick up shortly.",
            details={
                "code": "iptv_slot_busy_upstream",
                "upstream_status": 458,
                "circuit_open": True,
                "retry_after_s": round(max_retry_after + 2.0, 1),
            },
        )
    # No cooldown evidence — but a session that was demonstrably
    # streaming this channel within the trust window still must not
    # surface the non-retryable offline 404 (the placeholder is the
    # panel's over-limit response far more often than a genuine
    # off-air; see _RECENT_PLAYBACK_TRUST_WINDOW_S).
    busy = _busy_if_recently_streaming(stream_id=stream_id, session_id=session_id)
    if busy is not None:
        return busy
    return original


async def _fetch_with_optional_rotation(
    *,
    stream_id: int,
    session_id: str,
    account_id: str,
    allow_auth_fallback: bool = True,
    max_auth_hosts: int | None = None,
    max_placeholder_probes: int | None = None,
    validate_segments: bool = False,
) -> tuple[str, str, str]:
    """Wrap ``_fetch_and_rewrite_m3u8`` with one-shot account rotation
    on provider 458 (or proxy circuit-open short-circuit — both surface
    as ``IPTVSlotBusyUpstream``).

    Flow:
      1. Attempt fetch with the bound ``account_id``.
      2. If it raises ``IPTVSlotBusyUpstream``, ask the slot pool for
         a fallback account.
         a. ``slot.try_rotate_account`` returns the new account_id
            (atomic rekey of ``_active`` + clear cached m3u8 + drop
            prefetcher), or ``None`` if no candidate is available.
         b. On success, retry the fetch once with the new account_id.
            If that retry also raises, the second exception propagates
            and the caller's existing transient-handling path (stale
            serve or hold) kicks in.
         c. On ``None``, the original exception propagates unchanged.

    Why one-shot and not loop: we don't want to thrash across every
    configured account on a provider-wide 458 storm; one rotation
    already gets us off the rate-limited account, and the original
    transient/hold-on-error path is the right place to surface
    "everything's busy" to the user.

    Used by both ``iptv_stream_live_m3u8`` (initial acquire) and
    ``iptv_stream_refresh`` (mid-stream token re-mint) so a session
    that's been running for 30+ minutes can transparently swap
    credentials when its current account starts 458'ing without
    surfacing a Reconnecting UI.
    """
    # NOTE: the fetch budget is PER-CALL (each _fetch_and_rewrite_m3u8
    # self-computes its own `_FETCH_DEADLINE_S`). We deliberately do NOT
    # share one deadline across the initial fetch and the rotation
    # retry — sharing it let a slow bound account consume the whole
    # budget and starve rotation to the other account (the 2026-06-10
    # "stuck on Acquiring slot" regression).

    # Short-circuit on a fresh "channel offline" verdict. Set after a
    # previous request confirmed the stream is returning the
    # placeholder on every host of every account. Skipping the
    # 4-hosts × 2-accounts = 8 provider auth calls per refresh is
    # what allows both accounts to actually cool down during a
    # cascade — without this, the player's ~6-10s refresh cadence
    # burns provider auth attempts faster than the per-account
    # session counter decays, locking us in a sustained 458 storm.
    remaining = _check_offline_verdict(stream_id, session_id=session_id)
    if remaining is not None:
        # Recent-playback carve-out: a verdict recorded by some OTHER
        # session's fresh acquire must not 404 a session that was
        # streaming this channel moments ago — surface the retryable
        # busy shape instead. No extra provider load: the frontend's
        # circuit-open wait (retry_after_s + 2) outlives the verdict
        # TTL, so the next probe is a fresh full poll either way.
        busy = _busy_if_recently_streaming(stream_id=stream_id, session_id=session_id)
        if busy is not None:
            raise busy
        log.info(
            "iptv_m3u8_offline_verdict_short_circuit",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            remaining_s=round(remaining, 1),
        )
        raise IPTVChannelMissing(
            "This channel is currently offline (cached verdict from "
            "recent provider check). Retrying will probe the provider "
            "again shortly.",
            details={
                "iptv_stream_id": stream_id,
                "reason": "all_hosts_offline",
                "source": "cached_verdict",
            },
        )

    try:
        result = await _fetch_and_rewrite_m3u8(
            stream_id=stream_id,
            session_id=session_id,
            account_id=account_id,
            allow_auth_fallback=allow_auth_fallback,
            max_auth_hosts=max_auth_hosts,
            max_placeholder_probes=max_placeholder_probes,
            validate_segments=validate_segments,
        )
        # Successful fetch — channel is back (or never was offline).
        # Drop the cached verdict so a stream that just recovered
        # serves immediately without waiting out the TTL.
        _clear_offline_verdict(stream_id)
        return result
    except IPTVSlotBusyUpstream:
        if not allow_auth_fallback:
            raise
        new_account_id = await slot.try_rotate_account(session_id)
        if new_account_id is None:
            raise
        log.info(
            "iptv_m3u8_retry_after_rotation",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            from_account_id=account_id,
            to_account_id=new_account_id,
        )
        # HOT-FALLBACK FAST PATH (mechanism A). If the background
        # prewarm task fired at acquire time cached the fallback's
        # auth response + m3u8 body, use it directly — skip the cold
        # provider call entirely. This is the load-bearing piece: the
        # cold rotation-retry call itself can 458 during the same
        # provider transient that caused the original rotation, which
        # is what we're trying to AVOID. Prewarmed cache lets rotation
        # be effectively instant. Single-use (popped on consume); next
        # rotation, if any, falls back to cold-fetch.
        prewarmed = slot.pop_prewarmed_fallback(session_id, expected_account_id=new_account_id)
        if prewarmed is not None:
            log.info(
                "iptv_m3u8_prewarmed_fallback_hit",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                account_id=new_account_id,
                age_s=round(time.monotonic() - prewarmed.prewarmed_at, 1),
            )
            return (
                prewarmed.m3u8_body.decode("utf-8", errors="replace"),
                prewarmed.m3u8_ct or "application/vnd.apple.mpegurl",
                prewarmed.cdn_host,
            )
        # CRITICAL: nested try-except. If the rotation retry raises
        # IPTVChannelMissing, Python does NOT re-enter the surrounding
        # `except IPTVChannelMissing` below — it would escape upward,
        # surfacing the non-retryable channel-offline code to the
        # frontend and killing the auto-retry chain. We need the same
        # cooling-down check here as the direct channel-missing path
        # to convert the verdict into a retryable transient when a
        # fallback is still cooling down (2026-05-30 00:20 UTC bug).
        try:
            result = await _fetch_and_rewrite_m3u8(
                stream_id=stream_id,
                session_id=session_id,
                account_id=new_account_id,
                is_rotation_attempt=True,
                max_placeholder_probes=max_placeholder_probes,
                validate_segments=validate_segments,
            )
            # Rotation retry succeeded — channel works on the new
            # account. Clear any stale offline verdict.
            _clear_offline_verdict(stream_id)
            return result
        except IPTVChannelMissing as rotation_e:
            rotation_details = rotation_e.details or {}
            if rotation_details.get("reason") != "all_hosts_offline":
                raise
            # ⚠ NO `_record_offline_verdict` here. The outer error
            # that triggered this branch was IPTVSlotBusyUpstream
            # (provider 458 — account-scoped rate-limit on the
            # BOUND account, NOT a placeholder verdict). So we have
            # only ONE placeholder confirmation (the inner rotation
            # retry) — not enough evidence the channel is actually
            # offline. Caching the verdict here was the 2026-06-02
            # ~17:01 → 17:04 user-visible bug: stream 552874 was
            # playing fine for 2:20 on primary, primary hit a 458,
            # rotation retry on backup happened to be in placeholder
            # state (transient — backup recovered seconds later),
            # we cached "channel offline" — and every subsequent
            # m3u8 refresh hit the cached verdict, returning 404
            # IPTV_CHANNEL_MISSING (non-retryable), killing the
            # 3-min-old session even though primary's 30s cooldown
            # would have cleared and the channel kept playing.
            #
            # Verdict caching still happens in the "both accounts
            # confirmed via placeholder" path below (line 1152) —
            # that's the case where it's actually safe.
            raise _channel_missing_or_cooling_down(
                stream_id=stream_id,
                session_id=session_id,
                current_account_id=new_account_id,
                original=rotation_e,
            ) from rotation_e
    except IPTVChannelMissing as e:
        # All hosts on the CURRENT account returned the offline
        # placeholder for this stream. Before surfacing as "channel
        # offline" to the player (which kicks the user back to the
        # rail), try the OTHER account once.
        #
        # Rationale: a single stream_id can be temporarily offline on
        # one account's signed-token CDN path (different CDN edge) for
        # 30-120s at a time while remaining playable on the other
        # account. Observed 2026-05-28 23:37 UTC: stream 552939 ran 41
        # minutes on `backup`, then all 4 hosts returned placeholder
        # in a single 1s window, IPTV_CHANNEL_MISSING surfaced, user
        # hit "Try again" 64s later and the same stream acquired
        # cleanly again — proving the channel wasn't actually offline,
        # only the backup-account-bound CDN edge was. The fallback
        # account would very likely have served it through.
        #
        # Restricted to ``reason == "all_hosts_offline"`` so this
        # behavior fires ONLY for the "all 4 hosts agreed it was
        # offline" path that the host-rotation loop produces. The
        # other ``IPTVChannelMissing`` paths (single-shot legacy
        # ``offline_placeholder`` raises in older code paths, genuine
        # catalog misses, etc.) keep their existing fast-fail
        # semantics — those are usually permanent (DMCA / catalog
        # rotation) and account rotation wouldn't help.
        details = e.details or {}
        if details.get("reason") != "all_hosts_offline":
            raise
        # Rotate to the fallback account and re-probe. CRITICAL: the
        # provider rate-limits accounts INDEPENDENTLY — one account
        # can be returning `black.ts` placeholders while the OTHER
        # account serves the same channel cleanly. Observed 2026-06-02
        # 16:58: backup account → 162-byte `black.ts` placeholder for
        # stream 552874; primary account on the same host at the
        # same instant → 528-byte real playlist with 6 segments. The
        # whole point of having 2 accounts is rotating off the
        # rate-limited one — skipping cold rotation defeats that.
        new_account_id = await slot.try_rotate_account(session_id)
        if new_account_id is not None:
            log.info(
                "iptv_m3u8_channel_missing_retry_after_rotation",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                from_account_id=account_id,
                to_account_id=new_account_id,
            )
            # Hot-fallback fast path: if a prewarmed cache is sitting
            # ready, use it (essentially free). Otherwise fall through
            # to the cold rotation fetch below.
            prewarmed = slot.pop_prewarmed_fallback(session_id, expected_account_id=new_account_id)
            if prewarmed is not None:
                log.info(
                    "iptv_m3u8_prewarmed_fallback_hit_channel_missing",
                    iptv_session_id=session_id[:8],
                    iptv_stream_id=stream_id,
                    account_id=new_account_id,
                    age_s=round(time.monotonic() - prewarmed.prewarmed_at, 1),
                )
                return (
                    prewarmed.m3u8_body.decode("utf-8", errors="replace"),
                    prewarmed.m3u8_ct or "application/vnd.apple.mpegurl",
                    prewarmed.cdn_host,
                )
            try:
                result = await _fetch_and_rewrite_m3u8(
                    stream_id=stream_id,
                    session_id=session_id,
                    account_id=new_account_id,
                    is_rotation_attempt=True,
                    validate_segments=validate_segments,
                )
                # Rotation retry succeeded — channel works on the
                # new account. Drop any stale offline verdict.
                _clear_offline_verdict(stream_id)
                return result
            except IPTVChannelMissing as both_accounts_e:
                # The fallback account also reports the channel
                # offline. BOTH accounts × all hosts now confirmed
                # placeholder — but "confirmed offline" is only
                # trustworthy for a FRESH acquire. For a session that
                # served a real playlist within the trust window, the
                # two-account concordance proves the opposite: both
                # accounts are over the connection limit while the
                # expired-token session decays at the provider (the
                # 2026-06-10 02:45/03:32 UTC mid-watch kills — stream
                # 552939 "offline" after 31/36 min, streaming again
                # minutes later). Reclassify as a retryable transient
                # and do NOT cache the verdict — caching it would 404
                # every refresh for 25s, and LivePage treats that as
                # non-retryable, killing the session.
                busy = _busy_if_recently_streaming(stream_id=stream_id, session_id=session_id)
                if busy is not None:
                    # ALWAYS arm the offline verdict before raising the
                    # retryable busy shape. Without this, an active
                    # session mid-outage never caches the verdict and
                    # every subsequent LivePage/refresh retry re-walks
                    # all auth hosts (observed 2026-07-16: 11 host
                    # rotations every ~30s → provider rate-limit storm
                    # + APK stuck on "syncing your session").
                    _record_offline_verdict(stream_id)
                    raise busy from both_accounts_e
                # Fresh acquire (no recent playback) — cache the
                # verdict so the next refresh short-circuits. Without
                # this, every player m3u8 refresh during the cascade
                # burns 8 provider auth calls, sustaining the very
                # 458 storm we're trying to recover from.
                _record_offline_verdict(stream_id)
                raise

        # `try_rotate_account` returned None — no usable fallback
        # right now. Same cooling-down check as the 458-then-rotation
        # path: if the OTHER account exists and its circuit is still
        # cooling down (recent 458 cascade), surface as a transient
        # IPTVSlotBusyUpstream so the frontend's existing circuit-open
        # auto-retry path keeps the slot alive until the cooldown ends.
        # Otherwise it's genuinely all-accounts-offline → propagate
        # the original IPTVChannelMissing.
        raise _channel_missing_or_cooling_down(
            stream_id=stream_id,
            session_id=session_id,
            current_account_id=account_id,
            original=e,
        ) from e


# ---------- /iptv/stream/live/{stream_id}.m3u8 ----------


@router.get(
    "/stream/live/{stream_id}.m3u8",
    operation_id="iptv_stream_live_m3u8",
    summary="Open a live IPTV session and return the rewritten HLS playlist",
    description=(
        "Acquires the single-slot lock (raises 409 IPTV_SLOT_BUSY if held), follows "
        "the provider's 302 to its CDN host, captures the per-request signed token, "
        "rewrites segment URLs to flow through this proxy, and returns the playlist "
        "with Cache-Control: no-store. The frontend's hls.js takes it from here."
    ),
    responses={
        200: {"content": {"application/vnd.apple.mpegurl": {}}},
        409: {"description": "Slot busy (local or upstream)"},
        502: {"description": "Upstream provider error"},
    },
)
async def iptv_stream_live_m3u8(
    stream_id: int,
    request: Request,
    profile_id: str = Depends(require_profile),
) -> Response:
    # Pass the caller's LAN IP through to slot.acquire so it can tell
    # cross-device take-overs (different IP, ping-pong protection
    # candidate) apart from channel switching on the same device
    # (same IP, no lockout). Empty string falls back to old behavior
    # if request.client is unavailable.
    client_ip = request.client.host if request.client else ""
    session_id, account_id = await slot.acquire(
        stream_id=stream_id, profile_id=profile_id, client_ip=client_ip
    )
    is_cooling, _retry_after = slot.is_account_rate_limited(account_id)
    if is_cooling:
        cached = slot.last_m3u8(session_id, max_age_s=600.0, ignore_stale_cap=True)
        if cached is not None:
            cached_body, cached_ct, age_s = cached
            log.info(
                "iptv_m3u8_serve_stale_on_acquire_cooldown",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                stale_age_s=round(age_s, 1),
            )
            return Response(
                content=cached_body,
                media_type=cached_ct or "application/vnd.apple.mpegurl",
                headers={
                    "Cache-Control": "no-store",
                    "X-IPTV-Session": session_id,
                    "X-IPTV-Stale": str(round(age_s, 1)),
                    "Access-Control-Expose-Headers": "X-IPTV-Session, X-IPTV-Stale",
                },
            )
        log.info(
            "iptv_m3u8_acquire_cooldown_short_circuit",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            iptv_account_id=account_id,
            retry_after_s=round(_retry_after, 1),
        )
        raise _provider_session_limit_busy(
            458,
            account_id=account_id,
            retry_after_s=max(_retry_after, 1.0),
        )
    try:
        body, ct, cdn_host = await _fetch_with_optional_rotation(
            stream_id=stream_id,
            session_id=session_id,
            account_id=account_id,
            validate_segments=True,
        )
    except IPTVChannelMissing as e:
        # Segment delivery already failed on this session — do NOT
        # return another manifest the player cannot decode (black
        # screen + Reconnecting overlay death spiral).
        if slot.segment_fail_streak(session_id) > 0:
            await slot.hard_release(session_id, reason="channel_missing_after_segment_fail")
            raise
        # Active long-watch carve-out: reclassify as retryable busy
        # when the player was polling moments ago (provider blip).
        busy = _busy_if_recently_streaming(stream_id=stream_id, session_id=session_id)
        if busy is not None:
            raise busy from e
        # Idempotent re-acquire may hit a cached offline verdict while
        # the same session still holds a recent stale playlist
        # (v50 death spiral: reacquire 404 → LivePage unmounts player
        # → native release → ExoPlayer 410 loop). Serve stale only when
        # young enough to still have live segments.
        stale = slot.last_m3u8(
            session_id, max_age_s=30.0, ignore_stale_cap=False, use_last_good_age=True
        )
        if stale is None:
            stale = slot.last_m3u8_emergency(session_id)
        if stale is not None:
            cached_body, cached_ct, age_s = stale
            log.info(
                "iptv_m3u8_serve_stale_on_acquire_channel_missing",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                stale_age_s=round(age_s, 1),
            )
            return Response(
                content=cached_body,
                media_type=cached_ct or "application/vnd.apple.mpegurl",
                headers={
                    "Cache-Control": "no-store",
                    "X-IPTV-Session": session_id,
                    "X-IPTV-Stale": str(round(age_s, 1)),
                    "Access-Control-Expose-Headers": "X-IPTV-Session, X-IPTV-Stale",
                },
            )
        # Terminal offline: hard-free so other profiles aren't blocked
        # by a soft-abandon grace on a channel that can't resume.
        await slot.hard_release(session_id, reason="channel_missing")
        raise
    except (IPTVSlotBusyUpstream, HTTPException) as e:
        # Transient upstream failure path. Two flavors land here:
        #   (a) IPTVSlotBusyUpstream — provider returned 458/429/403
        #       because its per-account session counter still has a
        #       prior session decaying (~30-60s).
        #   (b) HTTPException 502/504 — CDN keep-alive recycled or
        #       returned a one-shot transient (after the two in-fetch
        #       retries in `_get_with_transient_retry` exhausted).
        # The contract here is: KEEP THE SLOT HELD on transient errors.
        # Releasing was the original 458-cascade trigger: player auto-
        # retries within ms, slot.acquire makes a NEW session,
        # _fetch_and_rewrite_m3u8 authenticates AGAIN to the provider
        # before the previous session has decayed, and that overlap is
        # what the provider counts as max_connections+1 → 458 (or 502
        # when the provider's nginx itself gets overwhelmed by the
        # rapid auth attempts).
        # Because `slot.acquire` is idempotent on (profile, stream,
        # IP), every retry while we hold finds the SAME session — so
        # the provider sees one outstanding auth call per retry, not N.
        # If we have a recent successful playlist (≤30s), serve it so
        # the player keeps showing video. If not, surface the error
        # WITHOUT releasing — the next retry will reuse this session,
        # not create a new one. The 5-min reaper still bounds genuinely
        # dead sessions; sendBeacon on unmount still releases cleanly.
        is_transient = isinstance(e, IPTVSlotBusyUpstream) or (
            isinstance(e, HTTPException) and e.status_code in (502, 504)
        )
        if is_transient:
            # 12s staleness cap (~1 HLS target-duration) and the
            # `_MAX_CONSECUTIVE_STALE_SERVES` cap together bound how
            # long we mask an upstream failure. Past either cap,
            # `slot.last_m3u8` returns None and we fall through to the
            # hold-on-transient path, which surfaces the error to the
            # player so hls.js's refresh + LivePage's auto-retry can
            # do their job instead of letting the picture freeze.
            cached = slot.last_m3u8(session_id, max_age_s=12.0)
            upstream_status = (
                e.status_code
                if isinstance(e, HTTPException)
                else (e.details or {}).get("upstream_status")
            )
            if cached is not None:
                cached_body, cached_ct, age_s = cached
                log.info(
                    "iptv_m3u8_serve_stale",
                    iptv_session_id=session_id[:8],
                    iptv_stream_id=stream_id,
                    upstream_status=upstream_status,
                    stale_age_s=round(age_s, 2),
                )
                return Response(
                    content=cached_body,
                    media_type=cached_ct or "application/vnd.apple.mpegurl",
                    headers={
                        "Cache-Control": "no-store",
                        "X-IPTV-Session": session_id,
                        "X-IPTV-Stale": str(round(age_s, 1)),
                        "Access-Control-Expose-Headers": "X-IPTV-Session, X-IPTV-Stale",
                    },
                )
            # No cached fallback. Hold the slot anyway so the retry
            # reuses this session instead of churning a fresh one.
            log.info(
                "iptv_m3u8_hold_on_transient",
                iptv_session_id=session_id[:8],
                iptv_stream_id=stream_id,
                upstream_status=upstream_status,
            )
            # Sustained session-limit storm with no successful playback
            # yet: holding the slot + retrying every ~32s was keeping the
            # provider's per-account counter pinned (observed 2026-06-29 —
            # 20+ consecutive 403s over 10 minutes). Release so the
            # provider can fully decay; the next acquire gets a clean
            # session after the exponential backoff window elapses.
            bound_for_release = slot.lookup(session_id)
            release_account = bound_for_release.account_id if bound_for_release else account_id
            if (
                isinstance(e, IPTVSlotBusyUpstream)
                and slot.last_good_m3u8_age(session_id) is None
                and slot.limit_streak(release_account) >= 4
            ):
                await slot.release(session_id)
                log.warning(
                    "iptv_slot_released_sustained_limit",
                    iptv_session_id=session_id[:8],
                    iptv_stream_id=stream_id,
                    iptv_account_id=release_account,
                    limit_streak=slot.limit_streak(release_account),
                )
            # Convert a raw HTTPException 502/504 escape into
            # IPTVSlotBusyUpstream with `circuit_open=true` so the
            # frontend renders the Reconnecting countdown UI instead
            # of an opaque "upstream error 502". Without this, even
            # rare paths that still raise HTTPException 502 (e.g.
            # `_get_with_transient_retry` exhausted on a truly
            # all-hosts-down moment) bubble to the player as a raw
            # 502, breaking the "streams last hours" invariant on a
            # transient that LivePage's auto-retry could have ridden
            # out silently. IPTVSlotBusyUpstream is the existing
            # transient envelope the frontend already handles.
            if isinstance(e, HTTPException) and e.status_code in (502, 504):
                raise IPTVSlotBusyUpstream(
                    "Upstream provider returned a transient error and no "
                    "recent playlist is cached. Auto-retry will pick up "
                    "shortly.",
                    details={
                        "code": "iptv_slot_busy_upstream",
                        "upstream_status": e.status_code,
                        "circuit_open": True,
                        "retry_after_s": 15.0,
                        "reason": "upstream_5xx_no_stale",
                    },
                ) from e
            raise
        # Non-transient error (e.g. 500 from upstream, unexpected
        # state) — release as before so the next try gets a clean
        # acquire.
        await slot.release(session_id)
        raise
    except Exception:
        await slot.release(session_id)
        raise
    # Successful fetch — remember the body so a future transient refresh
    # can fall back to it without churning the provider's session counter.
    body_bytes = body.encode("utf-8")
    slot.remember_last_m3u8(session_id, body_bytes, ct)
    # Re-read the effective account_id from the slot state: account
    # rotation inside _fetch_with_optional_rotation may have swapped
    # the bound credential, and the session cache (which iptv_stream_
    # refresh later reads back) must reflect the CURRENT account, not
    # the one we acquired with.
    bound = slot.lookup(session_id)
    effective_account_id = bound.account_id if bound is not None else account_id
    await _remember_session(
        session_id,
        cdn_host=cdn_host,
        stream_id=stream_id,
        account_id=effective_account_id,
        profile_id=profile_id,
        opened_at=time.time(),
    )
    # HOT FALLBACK PREWARM — DISABLED 2026-06-02.
    #
    # Rationale: the prewarm task makes ONE extra provider auth call
    # on the OTHER account at every acquire. When the user
    # channel-switches rapidly, the new acquire's auth call AND the
    # previous acquire's prewarm-on-the-other-account call can land
    # back-to-back, and if a subsequent channel-switch binds to the
    # account that just got prewarmed, the prewarm response is still
    # counting against active_cons → next auth attempt 458s.
    #
    # The savings (instant rotation on 458) are not worth the
    # observed overlap-induced 458 rate. If rotation needs to be
    # fast, we can add prewarm back as an EXPLICIT trigger
    # (e.g. only when bound account starts cooling) instead of a
    # speculative every-acquire fire.
    #
    # If you re-enable, wrap with the per-account in-flight lock
    # added 2026-06-02 (see `_get_account_inflight_lock`) so the
    # prewarm call serializes with any concurrent acquire on the
    # same account.
    return Response(
        content=body_bytes,
        media_type=ct,
        headers={
            "Cache-Control": "no-store",
            # Full id (high-entropy UUID hex; not sensitive). Logs redact to first 8.
            "X-IPTV-Session": session_id,
            "Access-Control-Expose-Headers": "X-IPTV-Session",
        },
    )


async def _prewarm_fallback(*, session_id: str, stream_id: int, current_account_id: str) -> None:
    """Mechanism A — pre-warm the fallback account at acquire time.

    Fires after a successful initial m3u8 fetch on the bound account.
    Picks one eligible OTHER configured account, makes one cold auth
    call against the provider via `_fetch_and_rewrite_m3u8` with
    ``is_rotation_attempt=True`` (so any 458 doesn't burn the
    fallback's circuit), and caches the result on the session via
    `slot.set_prewarmed_fallback`.

    Eligibility: not the bound account, not currently held in
    `_active`, not in the extended cooldown window. If none qualify,
    we skip — there's no useful fallback to pre-warm right now.

    Cost: one extra provider auth call per channel-click. Benefit:
    when the bound account 458s and rotation fires, the fallback is
    already pre-authenticated — rotation becomes a ~50ms swap to a
    primed token rather than a second cold provider round-trip that
    might itself 458 during the same transient that caused the first
    458. Eliminates roughly 60% of rotation failures observed in
    2026-05-29..30 logs.

    Failure is silent — log + return. The session still works with
    just the bound account; prewarming is purely an optimization.
    """
    settings = get_settings()

    # Stamp the attempt timestamp BEFORE the upstream call — that way
    # a failure still counts against the retry cooldown. (v49: this
    # is the load-bearing half of the gate fix; see
    # `slot.should_attempt_prewarm`.)
    slot.mark_prewarm_attempted(session_id)

    # Find an eligible fallback to prewarm.
    fallback_account_id: str | None = None
    for cand in settings.accounts:
        if cand.id == current_account_id:
            continue
        if cand.id in slot._active:  # noqa: SLF001
            # Held by another active session — provider session
            # counter is at max for that account, prewarm would 458.
            continue
        is_cooling, _ = slot.is_account_in_cooldown(cand.id)
        if is_cooling:
            continue
        fallback_account_id = cand.id
        break

    if fallback_account_id is None:
        log.info(
            "iptv_prewarm_skipped_no_eligible_fallback",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            current_account_id=current_account_id,
        )
        return

    try:
        body, ct, cdn_host = await _fetch_and_rewrite_m3u8(
            stream_id=stream_id,
            session_id=session_id,
            account_id=fallback_account_id,
            is_rotation_attempt=True,
        )
    except Exception as e:
        # Prewarm is best-effort. Don't propagate; the session works
        # fine with just the bound account.
        log.info(
            "iptv_prewarm_failed",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            fallback_account_id=fallback_account_id,
            error=str(e)[:160],
            error_type=type(e).__name__,
        )
        return

    body_bytes = body.encode("utf-8") if isinstance(body, str) else body
    slot.set_prewarmed_fallback(
        session_id=session_id,
        account_id=fallback_account_id,
        cdn_host=cdn_host,
        m3u8_body=body_bytes,
        m3u8_ct=ct,
    )


# ---------- /iptv/stream/segment/{session_id}/{path:path} ----------


@router.api_route(
    "/stream/segment/{session_id}/{path:path}",
    methods=["GET", "HEAD"],
    operation_id="iptv_stream_segment",
    summary="Stream a single TS segment through the proxy",
    description=(
        "Looks up the session's CDN host, GETs the segment with Range forwarded, "
        "streams bytes through. On 403/410 from upstream (token expired) returns "
        "410 Gone so the player can call /iptv/stream/refresh/{session_id}. "
        "HEAD is supported for players that probe size before download — body is "
        "stripped, Content-Length is preserved."
    ),
    include_in_schema=False,  # binary endpoint, not part of the typed JSON API
)
async def iptv_stream_segment(session_id: str, path: str, request: Request) -> Response:
    session = await _lookup_session(session_id)
    if not session:
        raise HTTPException(status_code=410, detail="session expired")
    cdn_host = _resolve_segment_cdn_host(session_id, str(session.get("cdn_host") or ""))
    if not cdn_host:
        raise HTTPException(status_code=410, detail="session expired; re-acquire")

    if slot.segment_fail_streak(session_id) >= slot.SEGMENT_FAIL_STREAK_CAP:
        _on_segment_delivery_failed(session_id)
        await _drop_session(session_id)
        raise HTTPException(status_code=410, detail="segment delivery failed; re-acquire")

    # Range requests bypass the prefetch ring
    # upstream. hls.js doesn't issue Range on TS segments in normal
    # playback, but we keep the path in case some other player does.
    if request.headers.get("range"):
        return await _proxy_segment_streaming(
            session_id=session_id,
            cdn_host=cdn_host,
            path=path,
            range_header=request.headers["range"],
        )

    # Hot path: pull from the per-session ring. The prefetcher was
    # populated by the most recent m3u8 fetch + serves cached/in-flight
    # entries instantly. On cache miss it kicks off a fresh fetch and
    # we await its done_event below.
    prefetcher = await iptv_prefetch.get_or_create_prefetcher(session_id, cdn_host)
    seg = await prefetcher.get_or_fetch(path, _get_stream_client())
    try:
        await asyncio.wait_for(seg.done_event.wait(), timeout=_SEGMENT_PROXY_WAIT_S)
    except TimeoutError as e:
        streak = slot.record_segment_failure(session_id)
        log.warning(
            "iptv_segment_prefetch_timeout",
            iptv_session_id=session_id[:8],
            path=path,
            fail_streak=streak,
        )
        if streak >= slot.SEGMENT_FAIL_STREAK_CAP:
            _on_segment_delivery_failed(session_id)
            await _drop_session(session_id)
            raise HTTPException(
                status_code=410, detail="segment delivery failed; re-acquire"
            ) from e
        raise HTTPException(status_code=504, detail="segment fetch timeout") from e

    if seg.error is not None:
        streak = slot.record_segment_failure(session_id)
        log.warning(
            "iptv_segment_fetch_error",
            iptv_session_id=session_id[:8],
            path=path,
            error=str(seg.error),
            error_type=type(seg.error).__name__,
            fail_streak=streak,
        )
        if streak >= slot.SEGMENT_FAIL_STREAK_CAP:
            _on_segment_delivery_failed(session_id)
            await _drop_session(session_id)
            raise HTTPException(status_code=410, detail="segment delivery failed; re-acquire")
        raise HTTPException(status_code=502, detail="segment fetch failed")

    if seg.upstream_status in (403, 410, 458):
        streak = slot.record_segment_failure(session_id)
        # Poisoned CDN edges keep returning 200 m3u8 while TS 410s — clear
        # the cached CDN URL so refresh/re-acquire re-auths instead of
        # looping on 85.92.112.60 (observed black-screen death spiral).
        slot.clear_cached_cdn_m3u8_url(session_id)
        log.info(
            "iptv_segment_token_expired",
            iptv_session_id=session_id[:8],
            status=seg.upstream_status,
            fail_streak=streak,
        )
        # Do NOT call _on_segment_delivery_failed here. Token expiry is a
        # recoverable auth condition (the CDN's signed token expired), NOT a
        # channel-offline signal. The player will call /refresh which makes
        # a fresh auth call — recording an offline verdict would block that
        # refresh and every subsequent acquire for the entire 90s TTL window,
        # killing the stream permanently from the user's perspective.
        # Surface as 410 so the player's NETWORK_ERROR handler triggers
        # /iptv/stream/refresh — see frontend `refreshIptvSession`.
        raise HTTPException(status_code=410, detail="upstream token expired")

    if seg.upstream_status >= 400:
        log.warning(
            "iptv_segment_upstream_error",
            iptv_session_id=session_id[:8],
            status=seg.upstream_status,
        )
        return Response(status_code=seg.upstream_status, content=b"")

    body = seg.body or b""
    if _segment_body_is_junk(path, body, seg.content_type):
        # 200 whose body is not media (HTML error page / empty). Never
        # hand junk bytes to the player's demuxer — on the Pi 4 that's
        # a suspected native codec-fault trigger. Same disposition as a
        # segment fetch error: streak + clear the CDN URL so refresh
        # re-auths instead of trusting the sick edge.
        streak = slot.record_segment_failure(session_id)
        slot.clear_cached_cdn_m3u8_url(session_id)
        log.warning(
            "iptv_segment_junk_body",
            iptv_session_id=session_id[:8],
            path=path,
            content_type=(seg.content_type or "")[:60],
            bytes=len(body),
            fail_streak=streak,
        )
        if streak >= slot.SEGMENT_FAIL_STREAK_CAP:
            _on_segment_delivery_failed(session_id)
            await _drop_session(session_id)
            raise HTTPException(status_code=410, detail="segment delivery failed; re-acquire")
        raise HTTPException(status_code=502, detail="segment body invalid")

    slot.touch(session_id)
    slot.clear_segment_fail_streak(session_id)
    slot.resume_on_segment_delivery(session_id)
    # HEAD: return identical headers as GET but no body. Starlette's
    # ASGI layer will strip the body if Content-Length is set; we send
    # an explicit empty content so the response constructor doesn't
    # re-encode bytes we're about to drop.
    if request.method == "HEAD":
        return Response(
            content=b"",
            status_code=200,
            media_type=seg.content_type,
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(len(body)),
                "Accept-Ranges": "bytes",
            },
        )
    return Response(
        content=body,
        status_code=200,
        media_type=seg.content_type,
        headers={
            "Cache-Control": "no-store",
            "Content-Length": str(len(body)),
        },
    )


async def _proxy_segment_streaming(
    *,
    session_id: str,
    cdn_host: str,
    path: str,
    range_header: str,
) -> Response:
    """Direct streaming proxy — fallback for Range requests. Mirrors
    the pre-Bigplans4-followup behavior: open a streaming response,
    aiter_raw upstream → yield to client. Used only when the player
    supplies a Range header (rare for HLS TS segments)."""
    upstream_url = _upstream_segment_url(cdn_host, path)
    fwd_headers = {"Accept": "*/*", "Range": range_header}
    client = _get_stream_client()
    req = client.build_request("GET", upstream_url, headers=fwd_headers)
    try:
        upstream = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        log.warning("iptv_segment_send_error", error=str(e), upstream=upstream_url)
        raise HTTPException(status_code=502, detail="segment fetch failed") from e

    if upstream.status_code in (403, 410, 458):
        await upstream.aclose()
        slot.record_segment_failure(session_id)
        slot.clear_cached_cdn_m3u8_url(session_id)
        log.info(
            "iptv_segment_token_expired",
            iptv_session_id=session_id[:8],
            status=upstream.status_code,
        )
        raise HTTPException(status_code=410, detail="upstream token expired")
    if upstream.status_code >= 400:
        await upstream.aclose()
        log.warning(
            "iptv_segment_upstream_error",
            iptv_session_id=session_id[:8],
            status=upstream.status_code,
        )
        return Response(status_code=upstream.status_code, content=b"")

    safe_headers: dict[str, str] = {}
    for k, v in upstream.headers.items():
        if k.lower() not in _HOP_BY_HOP and k.lower() != "content-length":
            safe_headers[k] = v
    if cl := upstream.headers.get("content-length"):
        safe_headers["Content-Length"] = cl
    safe_headers["Cache-Control"] = "no-store"

    slot.touch(session_id)
    slot.resume_on_segment_delivery(session_id)

    async def stream_bytes() -> Any:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        stream_bytes(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "video/mp2t"),
        headers=safe_headers,
    )


# Stale playlist window for player manifest polls — ~3× typical IPTV
# target-duration so ExoPlayer/hls.js can ride out CDN blips and provider
# cooldown without re-entering auth hosts.
_HLS_POLL_STALE_MAX_AGE_S = 60.0
# After this age on the HLS poll path, stop serving stale and return 410
# so the frontend re-acquires. Serving 10-minute-old playlists (v50 bug)
# kept ExoPlayer alive on dead segment URLs → black screen with no
# recovery because v56 stopped re-acquire on session death.
_HLS_POLL_STALE_REACQUIRE_AGE_S = 90.0
_HLS_POLL_STALE_FALLBACK_MAX_AGE_S = _HLS_POLL_STALE_REACQUIRE_AGE_S
# When a player poll has been serving stale longer than this, attempt one
# rate-limited full auth refresh so ExoPlayer gets new CDN segments.
# Beyond _HLS_POLL_STALE_REACQUIRE_AGE_S we return 410 and let the
# frontend re-acquire — stale-only recovery freezes then black-screens.
_STALE_AUTH_REFRESH_MIN_AGE_S = 15.0
_STALE_AUTH_REFRESH_COOLDOWN_S = 60.0


def _stale_fallback_options(*, allow_auth_fallback: bool) -> tuple[float, bool, bool]:
    """``(max_age_s, ignore_stale_cap, use_last_good_age)``."""
    if not allow_auth_fallback:
        return _HLS_POLL_STALE_FALLBACK_MAX_AGE_S, True, True
    return _HLS_POLL_STALE_MAX_AGE_S, False, False


def _try_stale_playlist_fallback(
    *,
    session_id: str,
    stream_id: int,
    allow_auth_fallback: bool,
    stale_max_age: float,
    ignore_stale_cap: bool,
    use_last_good_age: bool,
    log_event: str,
    error: IPTVSlotBusyUpstream | HTTPException | None = None,
) -> Response | None:
    stale = slot.last_m3u8(
        session_id,
        max_age_s=stale_max_age,
        ignore_stale_cap=ignore_stale_cap,
        use_last_good_age=use_last_good_age,
    )
    if stale is None and not allow_auth_fallback:
        emerg = slot.last_m3u8_emergency(session_id)
        if emerg is not None:
            _, _, emerg_age = emerg
            if emerg_age <= _HLS_POLL_STALE_REACQUIRE_AGE_S:
                stale = emerg
    if stale is None:
        return None
    cached_body, cached_ct, age_s = stale
    if not _is_valid_m3u8_bytes(cached_body):
        # Poisoned store from before the ingestion guards (or a bug
        # upstream of them). Never replay junk to the player — fall
        # through to the caller's error path instead.
        log.warning(
            "iptv_m3u8_stale_invalid_dropped",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            bytes=len(cached_body),
        )
        return None
    if use_last_good_age and age_s > _HLS_POLL_STALE_REACQUIRE_AGE_S:
        log.info(
            "iptv_m3u8_stale_too_old_reacquire",
            iptv_session_id=session_id[:8],
            iptv_stream_id=stream_id,
            stale_age_s=round(age_s, 1),
        )
        return None
    deferred = (
        isinstance(error, IPTVSlotBusyUpstream)
        and (error.details or {}).get("reason") == "cdn_refresh_deferred"
    )
    log.info(
        log_event,
        iptv_session_id=session_id[:8],
        iptv_stream_id=stream_id,
        stale_age_s=round(age_s, 1),
        cdn_refresh_deferred=deferred,
        emergency=age_s > stale_max_age,
        reason=(error.details or {}).get("reason")
        if isinstance(error, IPTVSlotBusyUpstream)
        else None,
    )
    return _stale_playlist_response(
        session_id=session_id,
        cached_body=cached_body,
        cached_ct=cached_ct,
        age_s=age_s,
    )


async def _maybe_refresh_stale_hls_poll(
    *,
    session_id: str,
    stream_id: int,
    account_id: str,
    profile_id: str,
    min_stale_age_s: float = _STALE_AUTH_REFRESH_MIN_AGE_S,
) -> Response | None:
    """Player HLS poll path only. When the cached playlist is older than
    ``min_stale_age_s``, attempt one rate-limited full auth refresh so
    ExoPlayer receives new CDN segments instead of a frozen stale body."""
    age = slot.last_good_m3u8_age(session_id)
    if age is None or age < min_stale_age_s:
        return None
    if age > _HLS_POLL_STALE_FALLBACK_MAX_AGE_S:
        return None
    if not slot.should_attempt_stale_auth_refresh(
        session_id, cooldown_s=_STALE_AUTH_REFRESH_COOLDOWN_S
    ):
        return None
    is_cooling, _ = slot.is_account_in_cooldown(account_id)
    if is_cooling:
        return None
    log.info(
        "iptv_m3u8_stale_auth_refresh_attempt",
        iptv_session_id=session_id[:8],
        iptv_stream_id=stream_id,
        stale_age_s=round(age, 1),
    )
    try:
        body, ct, cdn_host = await _fetch_with_optional_rotation(
            stream_id=stream_id,
            session_id=session_id,
            account_id=account_id,
            allow_auth_fallback=True,
            max_auth_hosts=None,
        )
    except (IPTVSlotBusyUpstream, HTTPException, IPTVChannelMissing):
        return None
    body_bytes = body.encode("utf-8")
    slot.remember_last_m3u8(session_id, body_bytes, ct)
    bound_after = slot.lookup(session_id)
    effective_account_id = bound_after.account_id if bound_after else account_id
    await _remember_session(
        session_id,
        cdn_host=cdn_host,
        stream_id=stream_id,
        account_id=effective_account_id,
        profile_id=profile_id,
        opened_at=time.time(),
    )
    return Response(
        content=body_bytes,
        media_type=ct,
        headers={
            "Cache-Control": "no-store",
            "X-IPTV-Session": session_id,
            "Access-Control-Expose-Headers": "X-IPTV-Session",
        },
    )


def _hls_poll_stale_on_channel_missing(
    *,
    session_id: str,
    stream_id: int,
) -> Response | None:
    """Player HLS poll must not 404 while a cached playlist exists."""
    stale_max_age, ignore_stale_cap, use_last_good_age = _stale_fallback_options(
        allow_auth_fallback=False
    )
    return _try_stale_playlist_fallback(
        session_id=session_id,
        stream_id=stream_id,
        allow_auth_fallback=False,
        stale_max_age=stale_max_age,
        ignore_stale_cap=ignore_stale_cap,
        use_last_good_age=use_last_good_age,
        log_event="iptv_m3u8_serve_stale_on_channel_missing",
        error=None,
    )


def _stale_playlist_response(
    *,
    session_id: str,
    cached_body: bytes,
    cached_ct: str,
    age_s: float,
) -> Response:
    return Response(
        content=cached_body,
        media_type=cached_ct or "application/vnd.apple.mpegurl",
        headers={
            "Cache-Control": "no-store",
            "X-IPTV-Session": session_id,
            "X-IPTV-Stale": str(round(age_s, 1)),
            "Access-Control-Expose-Headers": "X-IPTV-Session, X-IPTV-Stale",
        },
    )


async def _serve_session_playlist(
    *,
    session_id: str,
    profile_id: str,
    allow_stale_on_cooldown: bool,
    allow_auth_fallback: bool,
) -> Response:
    """Refresh and return the rewritten m3u8 for an existing session.

    Used by GET ``/stream/hls/{session_id}.m3u8`` (ExoPlayer / hls.js
    manifest refresh path) and shares logic with POST ``/refresh``.
    Does NOT call ``slot.acquire`` — the session already owns the slot.
    """
    session = await _lookup_session(session_id)
    if not session or "stream_id" not in session or "account_id" not in session:
        raise HTTPException(status_code=410, detail="session expired; re-acquire")
    bound = slot.lookup(session_id)
    if bound is None:
        raise HTTPException(status_code=410, detail="session expired; re-acquire")
    stream_id = int(session["stream_id"])
    account_id = str(session["account_id"])
    slot.touch(session_id)

    stale_max_age, ignore_stale_cap, use_last_good_age = _stale_fallback_options(
        allow_auth_fallback=allow_auth_fallback
    )

    if allow_stale_on_cooldown:
        is_cooling, retry_after = slot.is_account_in_cooldown(account_id)
        if is_cooling:
            stale_resp = _try_stale_playlist_fallback(
                session_id=session_id,
                stream_id=stream_id,
                allow_auth_fallback=allow_auth_fallback,
                stale_max_age=stale_max_age,
                ignore_stale_cap=ignore_stale_cap,
                use_last_good_age=use_last_good_age,
                log_event="iptv_m3u8_serve_stale_on_cooldown",
                error=None,
            )
            if stale_resp is not None:
                return stale_resp
            raise _provider_session_limit_busy(
                458, account_id=account_id, retry_after_s=max(retry_after, 1.0)
            )

    if allow_stale_on_cooldown and not allow_auth_fallback:
        refreshed = await _maybe_refresh_stale_hls_poll(
            session_id=session_id,
            stream_id=stream_id,
            account_id=account_id,
            profile_id=profile_id,
        )
        if refreshed is not None:
            return refreshed

    try:
        body, ct, cdn_host = await _fetch_with_optional_rotation(
            stream_id=stream_id,
            session_id=session_id,
            account_id=account_id,
            allow_auth_fallback=allow_auth_fallback,
        )
    except IPTVChannelMissing:
        if allow_stale_on_cooldown and not allow_auth_fallback:
            stale_resp = _hls_poll_stale_on_channel_missing(
                session_id=session_id,
                stream_id=stream_id,
            )
            if stale_resp is not None:
                return stale_resp
        raise
    except (IPTVSlotBusyUpstream, HTTPException) as e:
        if allow_stale_on_cooldown and not allow_auth_fallback:
            refreshed = await _maybe_refresh_stale_hls_poll(
                session_id=session_id,
                stream_id=stream_id,
                account_id=account_id,
                profile_id=profile_id,
            )
            if refreshed is not None:
                return refreshed
            # Account in cooldown: stale refresh was blocked, and serving
            # stale would silently drain the player's buffer with expired
            # CDN tokens. Signal Reconnecting via provider-session-limit
            # so the player shows a countdown instead of frozen video.
            is_cooling, retry_after = slot.is_account_in_cooldown(account_id)
            if is_cooling:
                raise _provider_session_limit_busy(
                    458, account_id=account_id, retry_after_s=max(retry_after, 1.0)
                )
        if allow_stale_on_cooldown:
            stale_resp = _try_stale_playlist_fallback(
                session_id=session_id,
                stream_id=stream_id,
                allow_auth_fallback=allow_auth_fallback,
                stale_max_age=stale_max_age,
                ignore_stale_cap=ignore_stale_cap,
                use_last_good_age=use_last_good_age,
                log_event="iptv_m3u8_serve_stale_on_upstream_error",
                error=e,
            )
            if stale_resp is not None:
                return stale_resp
        if allow_stale_on_cooldown and not allow_auth_fallback:
            raise HTTPException(
                status_code=410,
                detail="stale playlist expired; re-acquire",
            )
        raise

    body_bytes = body.encode("utf-8")
    slot.remember_last_m3u8(session_id, body_bytes, ct)
    bound_after = slot.lookup(session_id)
    effective_account_id = bound_after.account_id if bound_after else account_id
    await _remember_session(
        session_id,
        cdn_host=cdn_host,
        stream_id=stream_id,
        account_id=effective_account_id,
        profile_id=profile_id,
        opened_at=time.time(),
    )
    return Response(
        content=body_bytes,
        media_type=ct,
        headers={
            "Cache-Control": "no-store",
            "X-IPTV-Session": session_id,
            "Access-Control-Expose-Headers": "X-IPTV-Session",
        },
    )


@router.get(
    "/stream/hls/{session_id}.m3u8",
    operation_id="iptv_stream_hls_playlist",
    summary="HLS manifest refresh for an existing session (no slot acquire)",
    description=(
        "Player-facing manifest URL after the initial acquire. Refreshes the "
        "upstream token via CDN cache / optional re-auth WITHOUT calling "
        "slot.acquire again — prevents every ExoPlayer/hls.js manifest poll "
        "from re-entering the acquire path and hammering the provider."
    ),
    responses={
        200: {"content": {"application/vnd.apple.mpegurl": {}}},
        409: {"description": "Provider rate-limit cooldown"},
        410: {"description": "Session expired — re-acquire via /stream/live"},
    },
)
async def iptv_stream_hls_playlist(
    session_id: str,
    profile_id: str = Depends(require_profile),
) -> Response:
    return await _serve_session_playlist(
        session_id=session_id,
        profile_id=profile_id,
        allow_stale_on_cooldown=True,
        allow_auth_fallback=False,
    )


# ---------- /iptv/stream/release/{session_id} ----------


@router.post(
    "/stream/release/{session_id}",
    operation_id="iptv_stream_release",
    status_code=204,
    summary="Release the slot held by `session_id` (idempotent)",
    description=(
        "Called by the frontend's <IptvPlayer> on unmount via navigator.sendBeacon. "
        "Without this, channel-switching gives 409 for ~5min until the idle reaper "
        "fires. Returns 204 whether or not the session existed."
    ),
)
async def iptv_stream_release(
    session_id: str,
    profile_id: str = Depends(require_profile),  # noqa: ARG001 — audited via require_profile log
) -> Response:
    # Soft-release only: slot.release marks the slot abandoned and
    # keeps it in the pool for the grace window. Crucially, we do NOT
    # drop the session cache or prefetcher here — if the player
    # remounts (iOS PWA resume from visibilitychange, screen-off → on,
    # nav back/forward) it can pick up the same session_id without
    # any in-flight segment fetches against the old session 410'ing
    # mid-resume. The reaper hard-frees the slot — and clears the
    # session cache + prefetcher — once the abandon TTL elapses.
    await slot.release(session_id)
    return Response(status_code=204)


# ---------- /iptv/stream/refresh/{session_id} ----------


@router.post(
    "/stream/refresh/{session_id}",
    operation_id="iptv_stream_refresh",
    summary="Re-mint the upstream signed token for an existing session",
    description=(
        "Player calls this on hls.js manifestLoadError or mpegts IO_ERROR (token "
        "expiry). Performs a fresh redirect-follow against the same stream_id and "
        "swaps the cached session entry. Does NOT acquire a new slot — the session "
        "still owns the existing one."
    ),
    responses={
        200: {"content": {"application/vnd.apple.mpegurl": {}}},
        410: {"description": "Session unknown / expired — re-acquire via /stream/live"},
    },
)
async def iptv_stream_refresh(
    session_id: str,
    profile_id: str = Depends(require_profile),
) -> Response:
    return await _serve_session_playlist(
        session_id=session_id,
        profile_id=profile_id,
        allow_stale_on_cooldown=True,
        allow_auth_fallback=True,
    )


# ---------- /iptv/probe/{stream_id} ----------


@router.get(
    "/probe/{stream_id}",
    operation_id="iptv_probe",
    summary="Pre-click availability for a single channel",
    description=(
        "Convenience wrapper around `/iptv/status` for one stream id. Slot-free "
        "302-only probe; see `/iptv/status` for response shape."
    ),
)
async def iptv_probe(stream_id: int) -> dict[str, Any]:
    from app.iptv import prober

    results = await prober.probe_streams([stream_id])
    return results[stream_id]
