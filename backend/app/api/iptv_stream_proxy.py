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
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import IPTVChannelMissing, IPTVSlotBusyUpstream
from app.iptv import prefetch as iptv_prefetch
from app.iptv import slot
from app.iptv.accounts import find_account
from app.iptv.client import get_xtream  # noqa: F401 — kept for future use, harmless
from app.iptv.deps import require_profile
from app.iptv.failover import healthy_host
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
            timeout=httpx.Timeout(settings.http_timeout_s, read=settings.iptv_stream_idle_timeout_s),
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


# ---------- shared: live m3u8 fetch + rewrite ----------


async def _fetch_and_rewrite_m3u8(
    *, stream_id: int, session_id: str, account_id: str
) -> tuple[str, str, str]:
    """Acquire upstream playlist, capture redirect host, rewrite segment URLs.

    Returns (rewritten_body, content_type, cdn_host). The ``account_id``
    selects which pooled credential set to use upstream — it's the
    account ``slot.acquire`` leased for this session.

    Raises HTTPException for bad upstream responses; raises IPTV* errors via
    failover.healthy_host on host issues.
    """
    settings = get_settings()
    account = find_account(settings.accounts, account_id)
    if account is None:
        # Should never happen — slot.acquire returned this id from the
        # same accounts list. Defense-in-depth in case of a hot reconfig.
        raise HTTPException(status_code=500, detail=f"unknown account_id {account_id!r}")
    host = await healthy_host(_get_stream_client(), settings=settings)
    upstream = (
        f"{host.rstrip('/')}/live/"
        f"{account.username}/{account.password}/{stream_id}.m3u8"
    )

    client = _get_stream_client()
    try:
        r = await client.get(upstream)
    except httpx.HTTPError as e:
        log.warning("iptv_m3u8_fetch_error", iptv_stream_id=stream_id, error=str(e))
        raise HTTPException(status_code=502, detail="upstream m3u8 fetch failed") from e

    # Provider behavior is one of three:
    #   1. 302 with Location header → live channel, follow to CDN host (common path)
    #   2. 200 with a "black.ts" / single-segment ENDLIST playlist → channel offline
    #      (provider returns a 15-second placeholder feed). Treat as unavailable.
    #   3. 200 with a real live playlist (segments absolute or relative to auth host)
    #      — observed rarely. Fall through and rewrite as best we can.
    if r.status_code == 302:
        location = r.headers.get("location")
        if not location:
            raise HTTPException(status_code=502, detail="upstream redirect missing Location")
        parsed = urlparse(location)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=502, detail="bad redirect URL")
        cdn_host = f"{parsed.scheme}://{parsed.netloc}"
        try:
            body_resp = await client.get(location)
        except httpx.HTTPError as e:
            log.warning("iptv_m3u8_cdn_fetch_error", iptv_stream_id=stream_id, error=str(e))
            raise HTTPException(status_code=502, detail="cdn m3u8 fetch failed") from e
        if body_resp.status_code != 200:
            log.warning(
                "iptv_m3u8_cdn_status",
                iptv_stream_id=stream_id,
                status=body_resp.status_code,
            )
            raise HTTPException(
                status_code=502, detail=f"cdn returned {body_resp.status_code}"
            )
        body_text = body_resp.text
        ct = body_resp.headers.get("content-type", "application/vnd.apple.mpegurl")
    elif r.status_code == 200:
        # Detect provider's "channel offline" placeholder. The marker is one or
        # more of: explicit `black.ts`, single-segment + #EXT-X-ENDLIST, or a
        # tiny payload (~150 bytes). Live channels never include #EXT-X-ENDLIST.
        body_text = r.text
        if "black.ts" in body_text or "#EXT-X-ENDLIST" in body_text:
            log.info(
                "iptv_channel_offline_placeholder",
                iptv_stream_id=stream_id,
                bytes=len(body_text),
            )
            raise IPTVChannelMissing(
                "This channel is currently offline (provider returned a placeholder feed). "
                "Try another channel — many in this category tend to come back later.",
                details={"iptv_stream_id": stream_id, "reason": "offline_placeholder"},
            )
        # Direct-200 live case (rare). Use the auth host as the segment base.
        cdn_host = f"http://{urlparse(upstream).netloc}"
        ct = r.headers.get("content-type", "application/vnd.apple.mpegurl")
    else:
        log.warning(
            "iptv_m3u8_unexpected_status",
            iptv_stream_id=stream_id,
            status=r.status_code,
        )
        if r.status_code in (404, 410):
            raise IPTVChannelMissing(
                "This channel id is not in the provider's catalogue.",
                details={"iptv_stream_id": stream_id},
            )
        if r.status_code in (403, 429, 458):
            # Provider rejected — most commonly because another device on this
            # subscription holds the slot (max_connections=1). Surface as the
            # honest "in use elsewhere" UX. 458 is a non-standard code Xtream
            # variants emit for "no free slots / session limit reached"; same
            # bucket as 403/429 from the user's POV.
            raise IPTVSlotBusyUpstream(
                "Provider rejected the request — another device is likely using this "
                "subscription right now (phone, TV, or another player).",
                details={
                    "code": "iptv_slot_busy_upstream",
                    "upstream_status": r.status_code,
                },
            )
        raise HTTPException(status_code=502, detail=f"upstream returned {r.status_code}")

    # Rewrite each '/hls/{prefix}/{file}' line to flow through our segment proxy.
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

    return rewritten, ct, cdn_host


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
    profile_id: str = Depends(require_profile),
) -> Response:
    session_id, account_id = await slot.acquire(stream_id=stream_id, profile_id=profile_id)
    try:
        body, ct, cdn_host = await _fetch_and_rewrite_m3u8(
            stream_id=stream_id, session_id=session_id, account_id=account_id
        )
    except Exception:
        # Acquire succeeded but fetch failed — release the slot so the next try works.
        await slot.release(session_id)
        raise
    await _remember_session(
        session_id,
        cdn_host=cdn_host,
        stream_id=stream_id,
        account_id=account_id,
        profile_id=profile_id,
        opened_at=time.time(),
    )
    return Response(
        content=body,
        media_type=ct,
        headers={
            "Cache-Control": "no-store",
            # Full id (high-entropy UUID hex; not sensitive). Logs redact to first 8.
            "X-IPTV-Session": session_id,
            "Access-Control-Expose-Headers": "X-IPTV-Session",
        },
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
    cdn_host = str(session["cdn_host"]).rstrip("/")

    # Range requests bypass the prefetch ring and stream directly from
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
        await asyncio.wait_for(seg.done_event.wait(), timeout=30.0)
    except TimeoutError as e:
        log.warning(
            "iptv_segment_prefetch_timeout",
            iptv_session_id=session_id[:8],
            path=path,
        )
        raise HTTPException(status_code=504, detail="segment fetch timeout") from e

    if seg.error is not None:
        log.warning(
            "iptv_segment_fetch_error",
            iptv_session_id=session_id[:8],
            path=path,
            error=str(seg.error),
            error_type=type(seg.error).__name__,
        )
        raise HTTPException(status_code=502, detail="segment fetch failed")

    if seg.upstream_status in (403, 410, 458):
        log.info(
            "iptv_segment_token_expired",
            iptv_session_id=session_id[:8],
            status=seg.upstream_status,
        )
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

    slot.touch(session_id)

    body = seg.body or b""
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
    upstream_url = f"{cdn_host}/{path}"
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
    await slot.release(session_id)
    await _drop_session(session_id)
    # Defensive: slot.release already drops the prefetcher when the
    # session was actually held, but if the slot was reaped earlier
    # there could still be a lingering prefetcher entry.
    await iptv_prefetch.drop_prefetcher(session_id)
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
    session = await _lookup_session(session_id)
    if not session or "stream_id" not in session or "account_id" not in session:
        raise HTTPException(status_code=410, detail="session expired; re-acquire")
    stream_id = int(session["stream_id"])
    account_id = str(session["account_id"])
    body, ct, cdn_host = await _fetch_and_rewrite_m3u8(
        stream_id=stream_id, session_id=session_id, account_id=account_id
    )
    await _remember_session(
        session_id,
        cdn_host=cdn_host,
        stream_id=stream_id,
        account_id=account_id,
        profile_id=profile_id,
        opened_at=time.time(),
    )
    slot.touch(session_id)
    return Response(content=body, media_type=ct, headers={"Cache-Control": "no-store"})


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
