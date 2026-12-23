"""Stream proxy for cuevana3 extracted m3u8/mp4 URLs.

Why parallel to stream_proxy.py: that module hard-codes the VidFast
URL shape `https://{host}/{prefix}/{token}/{path}`. cuevana providers
have heterogeneous URL shapes (`https://voe.sx/abc/def/master.m3u8`,
`https://d000d.com/.../video.mp4?token=...`, etc.) and each requires a
provider-specific Referer header. We store the full base URL per
stream_id and resolve sub-paths via urljoin.

Cache key: `cuevana_proxy:stream:{stream_id} → {base_url, referer, ua}`.
TTL: same as stream_proxy, 4× cache_ttl_m3u8_s — enough that a paused
session can resume within reason but short enough that signed-URL
expiry doesn't outlast our cache.
"""

from __future__ import annotations

import asyncio
import base64
import re
import secrets
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from contextlib import suppress
from curl_cffi import requests as cf_requests
from curl_cffi.requests import AsyncSession as CfAsyncSession
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import StreamUnavailable
from app.extractors import cf_proxy
from app.logging_config import get_logger

router = APIRouter(tags=["cuevana_stream"], include_in_schema=False)
log = get_logger(__name__)

HOP_BY_HOP = {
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


def _cache_key(stream_id: str) -> str:
    return f"cuevana_proxy:stream:{stream_id}"


async def remember_cuevana_stream(
    *,
    upstream_url: str,
    referer: str,
    user_agent: str,
    cookies: str = "",
    playlists_b64: dict[str, str] | None = None,
) -> str:
    """Persist upstream URL + auth + the captured m3u8 bodies under a
    fresh id. `playlists_b64` lets us serve every m3u8 (master +
    variants) the browser saw — provider tokens on these are typically
    single-use, so we can't refetch them."""
    settings = get_settings()
    stream_id = secrets.token_hex(8)
    await get_cache().set(
        _cache_key(stream_id),
        {
            "url": upstream_url,
            "referer": referer,
            "ua": user_agent,
            "cookies": cookies,
            "playlists_b64": playlists_b64 or {},
        },
        ttl=settings.cache_ttl_m3u8_s * 4,
    )
    return stream_id


async def _lookup(
    stream_id: str,
) -> tuple[str, str, str, str, dict[str, str], bool]:
    cached = await get_cache().get(_cache_key(stream_id))
    if not cached or not all(k in cached for k in ("url", "referer", "ua")):
        raise StreamUnavailable(
            "Cuevana stream id not recognized or expired. Re-resolve the title.",
            details={"stream_id": stream_id[:8] + "…"},
        )
    playlists = cached.get("playlists_b64") or {}
    if not isinstance(playlists, dict):
        playlists = {}
    return (
        str(cached["url"]),
        str(cached["referer"]),
        str(cached["ua"]),
        str(cached.get("cookies", "")),
        playlists,
        bool(cached.get("from_hls", False)),
    )


def _ts_decoy_prefix_len(head: bytes, max_offset: int = 2048) -> int:
    """Bytes of junk prepended before a real MPEG-TS payload, or 0.

    Returns 0 when the body already starts with a TS sync byte (nothing to
    strip) or when no convincing TS pattern is found (not a disguised .ts —
    leave it completely alone; mp4/fMP4/WebVTT must pass through untouched).

    Detection requires 0x47 repeating on the 188-byte packet grid several
    times over, not just a single 0x47 — arbitrary binary hits one byte
    value constantly, and a false positive here would silently corrupt a
    valid segment. `max_offset` bounds the scan: real decoys are tens of
    bytes (70 observed), so anything further out is coincidence.
    """
    if not head or head[0] == 0x47:
        return 0
    limit = min(len(head), max_offset)
    for off in range(1, limit):
        if head[off] != 0x47:
            continue
        # Need at least 4 consecutive on-grid sync bytes inside what we have.
        checks = [off + i * 188 for i in range(1, 5)]
        if checks[-1] >= len(head):
            continue
        if all(head[p] == 0x47 for p in checks):
            return off
    return 0


def _rewrite_playlist(
    *,
    body: str,
    base_url: str,
    referer: str,
    ua: str,
    cookies: str,
    new_id_for: dict[str, str],
    playlists_b64: dict[str, str] | None = None,
    proxy_origin: str = "",
) -> tuple[str, list[tuple[str, str]]]:
    """Rewrite absolute URLs in a playlist to go back through this proxy.

    Relative URLs in segment positions are LEFT untouched — the player
    will resolve them against the proxy URL.

    Master-playlist VARIANT refs are filtered: if we have multiple
    captured variants we keep them all; if we only have one quality
    we drop the others. Providers sign each variant URL when their
    own player picks it, so the un-picked variants 403 on direct
    fetch — exposing them via our proxy would just give the
    downstream player a broken option to try.

    `proxy_origin` is the absolute origin (`scheme://host[:port]`) the
    DOWNSTREAM player uses to reach us — set from the inbound request.
    When non-empty, segment refs are emitted as FULL absolute URLs
    (`{proxy_origin}/cuevana/stream/{sid}/segment`) rather than
    path-absolute (`/cuevana/stream/{sid}/segment`).

    Why this matters: iOS Safari's native HLS implementation (used in
    the iOS PWA — Hls.isSupported() returns false there) sometimes
    resolves path-absolute segment refs against the DOCUMENT origin
    rather than the manifest origin. That causes segments to be fetched
    from the Vite dev server, which returns index.html → player hangs
    on "Loading stream…". Emitting full absolute URLs removes all
    ambiguity.
    """
    base_dir = base_url.rsplit("/", 1)[0] + "/"
    base_origin = "{0.scheme}://{0.netloc}".format(urlsplit(base_url))
    new_streams: list[tuple[str, str]] = []
    out_lines: list[str] = []
    KEY_RE = re.compile(r'(URI=")([^"]+)(")')

    # Set of cached path-keys we can serve (path-only, query stripped).
    cached_paths: set[str] = set()
    if playlists_b64:
        cached_paths = {u.split("?", 1)[0] for u in playlists_b64.keys()}

    def _register_or_reuse(absolute_url: str) -> str:
        if absolute_url in new_id_for:
            return new_id_for[absolute_url]
        sid = secrets.token_hex(8)
        new_id_for[absolute_url] = sid
        new_streams.append((sid, absolute_url))
        return sid

    def _resolve(s: str) -> str:
        return s if s.startswith("http") else urljoin(base_dir, s)

    # When we encounter `#EXT-X-STREAM-INF:…` followed by a URL line,
    # the URL is the variant reference. We buffer the #EXT line and
    # only emit it if the variant is one we can serve.
    pending_inf: str | None = None

    for line in body.splitlines():
        line_stripped = line.strip()
        if not line_stripped:
            if pending_inf is not None:
                # Spec-wise, blank line should not appear between
                # #EXT-X-STREAM-INF and its URI. If it does we drop
                # the pending inf to keep the output well-formed.
                pending_inf = None
            out_lines.append(line)
            continue
        if line_stripped.startswith("#EXT-X-STREAM-INF:"):
            pending_inf = line
            continue
        if line_stripped.startswith("#"):
            # #EXT-X-I-FRAME-STREAM-INF carries the URI in an attribute;
            # only emit it when we can serve that URI from cache.
            if "EXT-X-I-FRAME-STREAM-INF" in line_stripped and 'URI="' in line_stripped:
                uri_part = line_stripped.split('URI="', 1)[1].split('"', 1)[0]
                abs_uri = _resolve(uri_part)
                if cached_paths and abs_uri.split("?", 1)[0] not in cached_paths:
                    continue  # drop the line
            # Inline URI rewrites (#EXT-X-KEY etc.)
            def repl(m: re.Match[str]) -> str:
                ref = m.group(2)
                if ref.startswith("http"):
                    sid = _register_or_reuse(ref)
                    return f'{m.group(1)}{proxy_origin}/cuevana/stream/{sid}/segment{m.group(3)}'
                return m.group(0)
            out_lines.append(KEY_RE.sub(repl, line))
            continue

        # Data line — either a variant ref (after pending_inf) or a
        # segment / sub-playlist URL.
        if pending_inf is not None:
            # Variant reference. Only keep if we can serve it.
            variant_abs = _resolve(line_stripped)
            if cached_paths and variant_abs.split("?", 1)[0] not in cached_paths:
                # Drop both the #EXT-X-STREAM-INF and this URL.
                pending_inf = None
                continue
            out_lines.append(pending_inf)
            pending_inf = None
            # Keep variant ref as relative when input was relative
            # (so the player resolves through our proxy path).
            if line_stripped.startswith("http"):
                sid = _register_or_reuse(line_stripped)
                out_lines.append(f"{proxy_origin}/cuevana/stream/{sid}/segment")
            else:
                out_lines.append(line)
            continue

        if line_stripped.startswith("http://") or line_stripped.startswith("https://"):
            sid = _register_or_reuse(line_stripped)
            out_lines.append(f"{proxy_origin}/cuevana/stream/{sid}/segment")
        elif line_stripped.startswith("/"):
            absolute = base_origin + line_stripped
            sid = _register_or_reuse(absolute)
            out_lines.append(f"{proxy_origin}/cuevana/stream/{sid}/segment")
        else:
            out_lines.append(line)
    return "\n".join(out_lines), new_streams


def _first_hop(value: str | None) -> str:
    """The client-facing value of a possibly multi-hop X-Forwarded-* header.

    Each proxy appends its own hop: behind Cloudflare Tunnel + the Vite
    proxy, X-Forwarded-Proto arrives as "https,http". The leftmost entry
    is what the browser actually used.
    """
    return (value or "").split(",")[0].strip()


def public_origin(request: Request) -> str:
    """The origin the downstream player used to reach us (scheme://host)."""
    proto = _first_hop(request.headers.get("x-forwarded-proto")) or request.url.scheme
    host = (
        _first_hop(request.headers.get("x-forwarded-host"))
        or request.headers.get("host")
        or request.url.netloc
    )
    return f"{proto}://{host}"


@router.get("/cuevana/stream/{stream_id}/{path:path}")
async def cuevana_stream_proxy(
    stream_id: str, path: str, request: Request
) -> Response:
    settings = get_settings()
    base_url, referer, ua, cookies, playlists_b64, from_hls = await _lookup(stream_id)

    # Compute the origin the DOWNSTREAM player used to reach us. We
    # bake this into every rewritten segment URL so the player has no
    # URL-resolution ambiguity (see _rewrite_playlist docstring — iOS
    # Safari native HLS bug). Honor X-Forwarded-* if a reverse proxy
    # ever sits in front; otherwise use the raw request URL.
    proxy_origin = public_origin(request)

    # Compose upstream URL from base + path + query.
    #
    # FastAPI's `{path:path}` matcher only captures the path part —
    # query string lives in `request.url.query`. Variant playlists
    # AND segments on streamwish/playnixes/premilkyway carry a signed
    # `?t=...&s=...&e=...` token that the CDN gates on; dropping the
    # query yields 403 instantly. We re-attach it on every forward.
    base_dir = base_url.rsplit("/", 1)[0] + "/"
    qs = str(request.url.query)
    if path in ("", "playlist.m3u8", "segment"):
        # Caller asked for the top-level. base_url already carries its
        # own query (the master.m3u8 token), so just use it as-is.
        upstream_url = base_url
    elif qs:
        upstream_url = urljoin(base_dir, f"{path}?{qs}")
    else:
        upstream_url = urljoin(base_dir, path)

    # If the upstream host is IP-blocked AND the CF Worker is
    # configured, rewrite the URL to go through the Worker. The
    # Worker reads X-* meta headers and re-emits the request from
    # CF's edge IPs — which the CDN trusts.
    def _build_fetch(via_proxy: bool) -> tuple[str, dict[str, str]]:
        """(url, headers) for a direct or Worker-routed fetch of
        `upstream_url`. Factored out so the IP-block retry below can
        rebuild BOTH — the Worker needs the X-* meta header set, not the
        direct Referer/UA/Cookie set, so flipping the URL alone is not
        enough."""
        if via_proxy:
            # Worker reads these synthesized headers + applies them as
            # actual Referer/UA/Cookie on the upstream fetch.
            h = cf_proxy.headers_for_proxy(
                referer=referer, user_agent=ua, cookies=cookies or None
            )
            h["Accept"] = "*/*"
            h["Accept-Encoding"] = "identity"
            url = cf_proxy.proxify(upstream_url)
        else:
            h = {
                "Referer": referer,
                "User-Agent": ua,
                "Accept": "*/*",
                "Accept-Encoding": "identity",
                "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
                # Sec-Fetch-* — provider CDNs (especially behind Cloudflare)
                # increasingly gate on these. Match what a real browser sends
                # when an HLS player fetches segments from a cross-origin CDN.
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "cross-site",
            }
            if cookies:
                h["Cookie"] = cookies
            url = upstream_url
        # Range is forwarded for progressive mp4 (seeking depends on it) but
        # NOT for HLS media refs. An HLS segment may carry a decoy prefix that
        # we strip, which shifts every byte offset — honoring a client Range
        # against unstripped upstream coordinates would hand back misaligned
        # data. Segments are ~2MB and players accept a plain 200, so full-fetch
        # is the correct trade. iOS AVPlayer probes segments with
        # `Range: bytes=0-1023`; without this it got the raw PNG decoy and
        # refused to start playback.
        if (rng := request.headers.get("range")) and not from_hls:
            h["Range"] = rng
        return url, h

    # If the upstream host is IP-blocked AND the CF Worker is
    # configured, rewrite the URL to go through the Worker.
    via_cf_proxy = cf_proxy.should_proxy(upstream_url)
    fetch_url, fwd_headers = _build_fetch(via_cf_proxy)

    def _retry_via_proxy_possible() -> bool:
        """True when a failed DIRECT fetch is worth re-attempting through
        the Worker. A CDN alias we haven't seen before is indistinguishable
        from a healthy one until it drops us, so we learn on first failure
        instead of requiring the host be pre-listed."""
        return not via_cf_proxy and cf_proxy.can_proxy(upstream_url)

    # `endswith(".m3u8")` is wrong when the URL has a query string
    # (variants on streamwish carry `?t=…&s=…`). Match on the path
    # portion only.
    _upstream_no_qs = upstream_url.split("?", 1)[0]
    is_playlist = _upstream_no_qs.endswith(".m3u8") or path in ("", "playlist.m3u8")
    timeout = httpx.Timeout(settings.http_timeout_s, read=60.0)

    if is_playlist:
        # Use the pre-fetched body whenever we captured this exact
        # upstream URL during extraction. Provider tokens on master
        # AND variant playlists are single-use — refetching gives
        # 403. We pre-cache every .m3u8 the browser walked.
        #
        # Match BY PATH ONLY (ignore query string). The browser
        # captures variant URLs with whatever query token the
        # provider's JS appended client-side; the master playlist
        # references variants without those tokens. Both URLs serve
        # the same file content, so we strip queries on both sides
        # of the lookup.
        body: str | None = None
        used_cached_body = False
        _upath = upstream_url.split("?", 1)[0]
        cached_b64 = playlists_b64.get(upstream_url) or next(
            (b for u, b in playlists_b64.items() if u.split("?", 1)[0] == _upath),
            None,
        )
        if cached_b64:
            try:
                body = base64.b64decode(cached_b64).decode("utf-8", errors="strict")
                used_cached_body = True
            except (ValueError, UnicodeDecodeError):
                body = None
        if body is None:
            log.warning(
                "cuevana_proxy_playlist_cache_miss",
                want=upstream_url[:160],
                have_count=len(playlists_b64),
                have_keys=[u[:160] for u in list(playlists_b64.keys())[:5]],
            )
            # curl_cffi for direct fetches (Chrome's TLS+H2 fingerprint),
            # or our CF Worker for IP-blocked hosts (transparent rewrite
            # decided above via `cf_proxy.should_proxy`).
            async def _fetch_playlist(url: str, headers: dict[str, str]):
                return await asyncio.to_thread(
                    cf_requests.get,
                    url,
                    headers=headers,
                    impersonate="chrome131",
                    timeout=settings.http_timeout_s,
                )

            cf_resp = None
            try:
                cf_resp = await _fetch_playlist(fetch_url, fwd_headers)
            except Exception as e:
                # A direct fetch that dies before any bytes arrive is the
                # datacenter-IP TLS drop this Worker exists for (curl 28,
                # "0 bytes received"). Learn the host and retry through the
                # Worker rather than returning 502 — an empty 502 leaves
                # hls.js retrying a dead URL, which the user experiences as
                # a player stuck on "loading stream" forever.
                if not _retry_via_proxy_possible():
                    log.warning(
                        "cuevana_proxy_playlist_curl_cffi_error",
                        url=upstream_url[:120],
                        via_cf_proxy=via_cf_proxy,
                        error=str(e),
                    )
                    return Response(status_code=502, content=b"")
                learned = cf_proxy.mark_blocked(upstream_url)
                log.warning(
                    "cuevana_proxy_playlist_direct_failed_retrying_via_cf",
                    url=upstream_url[:120],
                    host=cf_proxy.host_of(upstream_url),
                    newly_learned=learned,
                    error=str(e),
                )
                via_cf_proxy = True
                fetch_url, fwd_headers = _build_fetch(True)
                try:
                    cf_resp = await _fetch_playlist(fetch_url, fwd_headers)
                except Exception as e2:
                    log.warning(
                        "cuevana_proxy_playlist_curl_cffi_error",
                        url=upstream_url[:120],
                        via_cf_proxy=True,
                        error=str(e2),
                    )
                    return Response(status_code=502, content=b"")
            if cf_resp.status_code >= 400:
                # 403/451/5xx on a direct fetch is the other IP-block shape
                # (handshake completes, origin refuses). Same retry.
                if _retry_via_proxy_possible():
                    learned = cf_proxy.mark_blocked(upstream_url)
                    log.warning(
                        "cuevana_proxy_playlist_direct_blocked_retrying_via_cf",
                        status=cf_resp.status_code,
                        url=upstream_url[:120],
                        host=cf_proxy.host_of(upstream_url),
                        newly_learned=learned,
                    )
                    via_cf_proxy = True
                    fetch_url, fwd_headers = _build_fetch(True)
                    with suppress(Exception):
                        cf_resp = await _fetch_playlist(fetch_url, fwd_headers)
                if cf_resp.status_code >= 400:
                    log.warning(
                        "cuevana_proxy_playlist_error",
                        status=cf_resp.status_code,
                        url=upstream_url[:120],
                        via_cf_proxy=via_cf_proxy,
                    )
                    return Response(status_code=cf_resp.status_code, content=b"")
            body = cf_resp.text
        # ALWAYS rewrite the playlist body — whether it came from the
        # pre-fetched cache OR a fresh upstream fetch. The previous
        # `if used_cached_body:` gate skipped rewriting on cache-miss
        # variants, which caused players to receive raw absolute CDN
        # URLs (cdn-centaurus.com/…) inline. Players then hit those
        # directly, getting CORS-blocked or IP-gated, manifesting to
        # the user as "stuck on loading stream".
        new_id_for: dict[str, str] = {}
        rewritten, new_streams = _rewrite_playlist(
            body=body,
            base_url=upstream_url,
            referer=referer,
            ua=ua,
            cookies=cookies,
            new_id_for=new_id_for,
            playlists_b64=playlists_b64,
            proxy_origin=proxy_origin,
        )
        for sid, sub_url in new_streams:
            await get_cache().set(
                _cache_key(sid),
                {
                    "url": sub_url,
                    "referer": referer,
                    "ua": ua,
                    "cookies": cookies,
                    "playlists_b64": playlists_b64,
                    # Every id minted here came out of a PLAYLIST rewrite, so
                    # it is an HLS media ref by construction. The segment
                    # handler uses this to full-fetch (ignoring client Range)
                    # so decoy-stripping can apply — see `from_hls` there.
                    "from_hls": True,
                },
                ttl=settings.cache_ttl_m3u8_s * 4,
            )
        return Response(
            content=rewritten,
            status_code=200,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "private, max-age=60"},
        )

    # Non-playlist (.ts segments / mp4 byte ranges). STREAM the upstream
    # response chunk-by-chunk instead of buffering the entire body.
    #
    # Why this is load-bearing: the doodstream CDN throttles large mp4
    # downloads to ~1.2 MB/s by design. The previous `cf_requests.get`
    # call buffered the ENTIRE response into RAM before returning,
    # bounded by a single `http_timeout_s` (10s). For a 485 MB mp4 that
    # meant the request timed out after downloading only ~12 MB, the
    # endpoint returned 502, and the player sat on a frozen buffering
    # icon (observed 2026-05-28 03:19 UTC, request_id ea099f8b-…).
    #
    # `curl_cffi.requests.AsyncSession.stream()` gives us an async
    # context-managed response we can iterate with `aiter_content()`,
    # yielding bytes to FastAPI's `StreamingResponse` as soon as they
    # arrive. Chrome TLS+H2 impersonation is preserved (same
    # `impersonate="chrome131"`); the only behavioral change is that
    # bytes are forwarded as they're received instead of after the
    # whole body has downloaded. The player starts playing on the first
    # chunk; the connection stays open for the duration of the mp4 (or
    # until the player issues a Range request for a different offset).
    #
    # Range headers (forwarded into `fwd_headers` above) work
    # transparently — upstream returns 206 with a Content-Range header
    # for the requested slice and we stream that slice through.
    #
    # Cleanup: the session + stream context are entered before
    # returning, and torn down inside the generator's `finally` so a
    # client disconnect (FastAPI cancels the generator) closes the
    # upstream connection cleanly.
    def _open_stream(url: str, headers: dict[str, str]):
        session = CfAsyncSession()
        return session, session.stream(
            "GET",
            url,
            headers=headers,
            impersonate="chrome131",
            # Connect timeout / initial-response timeout only — once
            # streaming starts the per-chunk wait is governed by curl's
            # low-speed-limit / overall idle behavior, not this value.
            timeout=settings.http_timeout_s,
        )

    session, stream_ctx = _open_stream(fetch_url, fwd_headers)
    try:
        cf_resp = await stream_ctx.__aenter__()
    except Exception as e:
        with suppress(Exception):
            await session.close()
        # Same IP-block learn-and-retry as the playlist path above. Without
        # it a rotated CDN alias returns 502 per segment and the player
        # stalls mid-playback instead of recovering.
        if not _retry_via_proxy_possible():
            log.warning(
                "cuevana_proxy_segment_curl_cffi_error",
                url=upstream_url[:120],
                via_cf_proxy=via_cf_proxy,
                error=str(e),
            )
            return Response(status_code=502, content=b"")
        learned = cf_proxy.mark_blocked(upstream_url)
        log.warning(
            "cuevana_proxy_segment_direct_failed_retrying_via_cf",
            url=upstream_url[:120],
            host=cf_proxy.host_of(upstream_url),
            newly_learned=learned,
            error=str(e),
        )
        via_cf_proxy = True
        fetch_url, fwd_headers = _build_fetch(True)
        session, stream_ctx = _open_stream(fetch_url, fwd_headers)
        try:
            cf_resp = await stream_ctx.__aenter__()
        except Exception as e2:
            with suppress(Exception):
                await session.close()
            log.warning(
                "cuevana_proxy_segment_curl_cffi_error",
                url=upstream_url[:120],
                via_cf_proxy=True,
                error=str(e2),
            )
            return Response(status_code=502, content=b"")

    if (
        cf_resp.status_code >= 400
        and via_cf_proxy
        and cf_proxy.is_runtime_learned(upstream_url)
    ):
        # The host is Worker-routed only because one direct fetch hiccuped
        # earlier. If the Worker refuses too (its allowlist 403s unknown
        # hosts; IP-bound tokens 403 from CF's IPs), that learning was
        # wrong: forget it and go direct, instead of failing every play
        # from this host until the next restart.
        status_via_cf = cf_resp.status_code
        with suppress(Exception):
            await stream_ctx.__aexit__(None, None, None)
        with suppress(Exception):
            await session.close()
        cf_proxy.unmark_blocked(upstream_url)
        log.warning(
            "cuevana_proxy_segment_worker_failed_retrying_direct",
            status=status_via_cf,
            host=cf_proxy.host_of(upstream_url),
        )
        via_cf_proxy = False
        fetch_url, fwd_headers = _build_fetch(False)
        session, stream_ctx = _open_stream(fetch_url, fwd_headers)
        try:
            cf_resp = await stream_ctx.__aenter__()
        except Exception as e3:
            with suppress(Exception):
                await session.close()
            log.warning(
                "cuevana_proxy_segment_curl_cffi_error",
                url=upstream_url[:120],
                via_cf_proxy=False,
                error=str(e3),
            )
            return Response(status_code=502, content=b"")

    if cf_resp.status_code >= 400:
        log.warning(
            "cuevana_proxy_segment_error",
            status=cf_resp.status_code,
            url=upstream_url[:120],
            via_cf_proxy=via_cf_proxy,
        )
        with suppress(Exception):
            await stream_ctx.__aexit__(None, None, None)
        with suppress(Exception):
            await session.close()
        return Response(status_code=cf_resp.status_code, content=b"")

    safe_headers: dict[str, str] = {}
    for k, v in cf_resp.headers.items():
        if k.lower() not in HOP_BY_HOP:
            safe_headers[k] = v
    # Pass Content-Length through unchanged when upstream gives it
    # (for 206 partial responses it correctly describes the slice).
    # When upstream doesn't set it, transfer-encoding chunked from
    # StreamingResponse handles the framing.

    # --- Decoy-header strip (vidhide / callistanise anti-hotlinking) ---
    #
    # Some provider CDNs prepend a junk image header to every .ts segment
    # and serve it as `image/png`, so a naive hotlinker gets bytes that no
    # demuxer accepts. Observed 2026-07-22 on callistanise.com: 70 bytes of
    # PNG magic ahead of a clean MPEG-TS payload (0x47 sync every 188B).
    # Their own web player strips it in JS.
    #
    # hls.js survives this — its TS probe scans for the sync pattern — but
    # the iOS PWA has no MSE, so it falls back to NATIVE HLS (AVPlayer),
    # which hard-rejects a segment declared `image/png` that opens with PNG
    # magic. Net effect on iPhone: segments download fine (HTTP 200, right
    # byte count) and playback never starts — a player stuck on
    # "Loading stream…" with no network error to point at.
    #
    # Only applied to full-body responses. A 206/Range reply is a slice of
    # a progressive mp4, where offset 0 isn't in play and stripping would
    # corrupt the stream.
    if from_hls:
        # We deliberately ignore client Range on HLS media (see _build_fetch),
        # so don't advertise range support — otherwise a player that asked for
        # a slice and got a 200 may keep retrying the range instead of
        # accepting the full segment.
        for k in [k for k in safe_headers if k.lower() == "accept-ranges"]:
            safe_headers.pop(k, None)

    strip_n = 0
    head = b""
    is_full_body = cf_resp.status_code == 200 and "range" not in {
        k.lower() for k in fwd_headers
    }
    if is_full_body:
        body_iter = cf_resp.aiter_content()
        with suppress(StopAsyncIteration):
            async for chunk in body_iter:
                head += chunk
                if len(head) >= 4096:
                    break
        strip_n = _ts_decoy_prefix_len(head)
        if strip_n:
            head = head[strip_n:]
            # Drop case-insensitively before re-adding. curl_cffi does not
            # normalize header case, so a plain `safe_headers["Content-Length"]
            # = ...` alongside an upstream "content-length" emits the field
            # TWICE, which is a malformed response (the client aborts and the
            # request surfaces as a 500 with an empty body).
            for k in [
                k
                for k in safe_headers
                if k.lower() in ("content-type", "content-length")
            ]:
                safe_headers.pop(k, None)
            safe_headers["content-type"] = "video/mp2t"
            if (cl := cf_resp.headers.get("content-length")) and cl.isdigit():
                safe_headers["content-length"] = str(max(0, int(cl) - strip_n))
            log.info(
                "cuevana_proxy_segment_decoy_stripped",
                bytes_stripped=strip_n,
                upstream_content_type=cf_resp.headers.get("content-type", ""),
                host=cf_proxy.host_of(upstream_url),
            )

    async def stream_chunks():
        try:
            if head:
                yield head
            if is_full_body:
                async for chunk in body_iter:
                    if chunk:
                        yield chunk
            else:
                async for chunk in cf_resp.aiter_content():
                    if chunk:
                        yield chunk
        finally:
            with suppress(Exception):
                await stream_ctx.__aexit__(None, None, None)
            with suppress(Exception):
                await session.close()

    media_type = cf_resp.headers.get("content-type", "application/octet-stream")
    if strip_n:
        media_type = "video/mp2t"

    return StreamingResponse(
        stream_chunks(),
        status_code=cf_resp.status_code,
        media_type=media_type,
        headers=safe_headers,
    )


async def probe_progressive(
    url: str, *, referer: str, user_agent: str, cookies: str = ""
) -> int:
    """Fetch the first 2 bytes of a progressive (mp4) stream the way the
    segment proxy will (direct, or via the Worker for blocked hosts, with
    the same direct -> Worker retry on a dropped connection). Returns the
    upstream HTTP status, or 0 when no response arrived at all.

    Used at resolve time so failover skips a source whose URL extracts fine
    but can't actually be played (e.g. a dood CDN node that 403s us),
    rather than handing the player a link that fails on the first request.
    Never used for HLS: playlist tokens can be single-use.
    """
    settings = get_settings()

    def _req(via_proxy: bool) -> tuple[str, dict[str, str]]:
        if via_proxy:
            h = cf_proxy.headers_for_proxy(
                referer=referer, user_agent=user_agent, cookies=cookies or None
            )
            target = cf_proxy.via_worker(url) or url
        else:
            h = {
                "Referer": referer,
                "User-Agent": user_agent,
                "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "cross-site",
            }
            if cookies:
                h["Cookie"] = cookies
            target = url
        h.update({"Accept": "*/*", "Accept-Encoding": "identity", "Range": "bytes=0-1"})
        return target, h

    async def _get(via_proxy: bool) -> int:
        target, h = _req(via_proxy)
        async with CfAsyncSession() as session:
            r = await session.get(
                target, headers=h, impersonate="chrome131",
                timeout=settings.http_timeout_s, stream=True,
            )
            status = r.status_code
            with suppress(Exception):
                await r.aclose()
            return status

    via = cf_proxy.should_proxy(url)
    try:
        return await _get(via)
    except Exception as e:
        log.info("cuevana_probe_error", host=cf_proxy.host_of(url), via_cf_proxy=via, error=str(e)[:160])
        if via or not cf_proxy.can_proxy(url):
            return 0
    try:
        return await _get(True)
    except Exception as e:
        log.info("cuevana_probe_error", host=cf_proxy.host_of(url), via_cf_proxy=True, error=str(e)[:160])
        return 0
