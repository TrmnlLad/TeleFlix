"""Repelisplus ad-free extraction — clean orchestrator.

Same architectural shape as cuevana's doo.lat path:

    discover_url(title)         — HTTP, regex on search results
    fetch_embeds(page)          — HTTP, regex on `<li data-server>`
    for each embed (Latino first):
        resolve_to_stream(url)  — HTTP-chain through wrappers
            → "m3u8" wins immediately, pass through proxy
            → "browser" falls back to patchright network capture
        validate(m3u8)          — range-fetch one segment, sanity-check
        if validated → return

ALL HTTP through `client.http_get` which transparently handles CF.
Patchright is touched ONLY when the static HTML chain dead-ends
(JS-generated m3u8s, anti-bot scripts) and again to warm CF cookies.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

from app.extractors import browser_pool, browser_pool_nodriver
from app.extractors.cuevana.base import (
    DEFAULT_UA,
    ExtractedStream,
    ExtractorError,
)
from app.logging_config import get_logger

from .client import http_get
from .discover import REPELISPLUS_BASE, discover_url, episode_url_for
from .embeds import fetch_embeds
from .wrappers import resolve_to_stream

log = get_logger(__name__)

ContentType = Literal["movie", "series"]

NAV_TIMEOUT_MS = 30_000
BROWSER_WAIT_MS = 22_000
POLL_INTERVAL_S = 0.4

# Validation: a real segment is at least 4 KB even on the head packet.
DEAD_SEGMENT_MAX_BYTES = 4096


async def _validate_segment(
    m3u8_url: str, *, referer: str
) -> tuple[bool, str]:
    """Range-fetch one segment to confirm upstream isn't a stub."""
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": referer,
        "Accept": "*/*",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }
    try:
        master = await http_get(m3u8_url, referer=referer, needs_cf=False)
        if master.status_code != 200:
            return False, f"master_status_{master.status_code}"
        text = master.text
        if "#EXTM3U" not in text:
            return False, "master_not_hls"

        media_url, media_text = m3u8_url, text
        if "#EXT-X-STREAM-INF" in text:
            for line in text.splitlines():
                s = line.strip()
                if s and not s.startswith("#") and ".m3u8" in s:
                    media_url = s if s.startswith("http") else urljoin(m3u8_url, s)
                    variant = await http_get(media_url, referer=referer, needs_cf=False)
                    if variant.status_code != 200:
                        return False, f"variant_{variant.status_code}"
                    media_text = variant.text
                    break

        for line in media_text.splitlines():
            s = line.strip()
            if (
                s
                and not s.startswith("#")
                and (".ts" in s or ".m4s" in s or ".mp4" in s)
            ):
                seg_url = s if s.startswith("http") else urljoin(media_url, s)
                seg = await http_get(
                    seg_url,
                    referer=referer,
                    needs_cf=False,
                    extra_headers={"Range": "bytes=0-8191"},
                )
                if seg.status_code not in (200, 206):
                    return False, f"seg_{seg.status_code}"
                body = seg.content
                if not body or len(body) < DEAD_SEGMENT_MAX_BYTES:
                    return False, f"seg_tiny_{len(body) if body else 0}"
                ctype = seg.headers.get("content-type", "").lower()
                # Accept anything declared as video, even when content-
                # type carries trailing junk like `video/mp2t, text/html`.
                if "video/" in ctype or "application/octet-stream" in ctype:
                    return True, "ok"
                if any(t in ctype for t in ("html", "json", "text/")):
                    return False, f"seg_ct_{ctype[:40]}"
                # Last-resort body inspection: MPEG-TS sync byte.
                if 0x47 in body[:256]:
                    return True, "ok_ts_sync"
                return False, f"seg_unknown_ct_{ctype[:40]}"
        return False, "no_segment_in_media"
    except Exception as e:
        return False, f"exc_{type(e).__name__}"


async def _browser_capture(
    page_url: str, *, referer: str
) -> tuple[str | None, dict[str, str]]:
    """Last-resort: open `page_url` in a stealth browser, capture
    first non-placeholder m3u8/mp4 from network. Uses nodriver if
    `TELEFLIX_USE_NODRIVER=1` is set (recommended for repelisplus —
    bypasses adsco.re/bookmsg/llvpn anti-bot detection), otherwise
    falls back to patchright.

    Returns (url, captured_headers).
    """
    if browser_pool_nodriver.is_enabled():
        return await _browser_capture_nodriver(page_url, referer=referer)
    return await _browser_capture_patchright(page_url, referer=referer)


async def _browser_capture_patchright(
    page_url: str, *, referer: str
) -> tuple[str | None, dict[str, str]]:
    captured: list[str] = []
    captured_headers: dict[str, str] = {}

    BLOCKED = (
        "127.0.0.1/no_video",
        "bkcdn.net/library/",
        "/preroll",
        "/intro.mp4",
        "i.bgicdn.com",
        "nupload.me/public/",
        "nupload.me/static/",
        "repelisplus.buzz/public/",
    )

    def on_req(req: Any) -> None:
        with suppress(Exception):
            u = req.url
            lower = u.lower()
            if any(b in lower for b in BLOCKED):
                return
            path = lower.split("?", 1)[0]
            is_stream = (
                path.endswith(".m3u8")
                or path.endswith(".mp4")
                or "/master.m3u8" in path
                or "/playlist.m3u8" in path
            )
            if not is_stream or captured:
                return
            captured.append(u)
            if not captured_headers:
                h = req.headers
                for k in (
                    "referer",
                    "user-agent",
                    "origin",
                    "accept",
                    "accept-language",
                ):
                    v = h.get(k)
                    if v:
                        captured_headers[k] = v

    async with browser_pool.lease_page() as page:
        page.on("request", on_req)
        try:
            await page.goto(
                page_url,
                referer=referer,
                wait_until="domcontentloaded",
                timeout=NAV_TIMEOUT_MS,
            )
        except Exception as e:
            log.warning("rp_browser_nav_failed", url=page_url[:120], error=str(e))
            return None, {}

        # Cuevana-parity dead-content fast-fail (mirror of the nodriver
        # path below). Keeps patchright symmetric so the bail-fast
        # behavior holds regardless of which engine extracted.
        await asyncio.sleep(0.6)
        with suppress(Exception):
            probe = await asyncio.wait_for(
                page.evaluate(
                    "JSON.stringify({"
                    "t: (document.title || '').slice(0, 200),"
                    "b: (document.body ? document.body.innerText.slice(0, 400) : '')"
                    "})"
                ),
                timeout=2.0,
            )
            import json as _json
            try:
                snap = _json.loads(probe) if isinstance(probe, str) else {}
            except Exception:
                snap = {}
            combined = f"{snap.get('t', '')} {snap.get('b', '')}".lower()
            DEAD_MARKERS = (
                "video not found",
                "file not found",
                "404 not found",
                "file was deleted",
                "video has been removed",
                "no longer available",
                "this video was deleted",
                "this file was deleted",
            )
            if any(m in combined for m in DEAD_MARKERS):
                log.info(
                    "repelisplus_dead_embed_page",
                    url=page_url[:120],
                    title_snippet=snap.get("t", "")[:80],
                )
                return None, {}

        # Nudge play affordances + viewport center + space.
        await asyncio.sleep(0.4)
        for sel in (
            "video",
            "button[aria-label*='play' i]",
            ".jw-icon-display",
            ".vjs-big-play-button",
            "#player",
            "img",
            "body",
        ):
            if captured:
                break
            with suppress(Exception):
                await page.click(sel, force=True, timeout=200)
                await asyncio.sleep(0.25)
        with suppress(Exception):
            vp = page.viewport_size or {"width": 1280, "height": 720}
            await page.mouse.click(vp["width"] // 2, vp["height"] // 2)
            await asyncio.sleep(0.3)
        with suppress(Exception):
            await page.keyboard.press("Space")
            await asyncio.sleep(0.3)

        deadline = asyncio.get_event_loop().time() + (BROWSER_WAIT_MS / 1000)
        while not captured and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(POLL_INTERVAL_S)

    return (captured[0] if captured else None), captured_headers


async def _browser_capture_nodriver(
    page_url: str, *, referer: str
) -> tuple[str | None, dict[str, str]]:
    """Stealth-mode capture via nodriver. Uses Chrome DevTools Protocol
    directly — no Playwright/Selenium bridge, no `--enable-automation`,
    no `navigator.webdriver`. The same Chrome the user runs.

    For repelisplus / nupload / waaw whose ad scripts detect
    patchright reliably (we observed 0 .m3u8 requests fire under
    patchright; nodriver opens the player iframe cleanly).
    """
    captured: list[str] = []
    captured_headers: dict[str, str] = {}
    # Track .ts segments the browser fetches. If we see ≥1, the player
    # is actually streaming → the CDN is serving the browser real bytes
    # → this stream is NOT DMCA'd. This is the only reliable signal
    # because curl_cffi/httpx validation from our backend returns a
    # 63-byte stub for the SAME URLs even though the browser plays
    # them fine. The CDN (sv2.ibra.lat / sv3.ibra.lat) gates segment
    # delivery on something we can't replicate via any TLS impersonation
    # profile (verified: chrome99..136, safari17..18, firefox133..135
    # ALL get the stub). See scripts/probe_segment_gate.py + probe_tls.py.
    ts_observed: list[str] = []

    BLOCKED = (
        "127.0.0.1/no_video",
        "bkcdn.net/library/",
        "/preroll",
        "/intro.mp4",
        "i.bgicdn.com",
        "nupload.me/public/",
        "nupload.me/static/",
        "repelisplus.buzz/public/",
    )

    try:
        import nodriver as uc  # noqa: F401 — import-test for failure path
    except Exception as e:
        log.warning("nodriver_import_failed_falling_to_patchright", error=str(e))
        return await _browser_capture_patchright(page_url, referer=referer)

    try:
        async with browser_pool_nodriver.lease_tab() as tab:
            import nodriver as uc
            from nodriver import cdp

            # Enable Network domain to receive request events.
            await tab.send(cdp.network.enable())

            def on_request_will_be_sent(event: Any) -> None:
                with suppress(Exception):
                    req = event.request
                    u = req.url
                    lower = u.lower()
                    if any(b in lower for b in BLOCKED):
                        return
                    path = lower.split("?", 1)[0]
                    # Track .ts requests — they prove the browser is
                    # actually streaming (and that the CDN trusts this
                    # session enough to serve real bytes).
                    if path.endswith(".ts") or path.endswith(".m4s"):
                        ts_observed.append(u)
                        return
                    is_stream = (
                        path.endswith(".m3u8")
                        or path.endswith(".mp4")
                        or "/master.m3u8" in path
                        or "/playlist.m3u8" in path
                    )
                    if not is_stream or captured:
                        return
                    captured.append(u)
                    if not captured_headers:
                        h = req.headers or {}
                        # nodriver returns headers dict-like with mixed case.
                        for k in (
                            "Referer",
                            "User-Agent",
                            "Origin",
                            "Accept",
                            "Accept-Language",
                        ):
                            v = h.get(k) or h.get(k.lower())
                            if v:
                                captured_headers[k.lower()] = v

            tab.add_handler(cdp.network.RequestWillBeSent, on_request_will_be_sent)

            # Set the referer for the navigation. CDP gives finer-grained
            # control than patchright's `page.goto(referer=)`.
            with suppress(Exception):
                await tab.send(
                    cdp.network.set_extra_http_headers(
                        headers=cdp.network.Headers(
                            {"Referer": referer, "User-Agent": DEFAULT_UA}
                        )
                    )
                )

            try:
                await asyncio.wait_for(tab.get(page_url), timeout=30)
            except Exception as e:
                log.warning(
                    "nodriver_nav_failed", url=page_url[:120], error=str(e)
                )
                return None, {}

            # Cuevana-parity fast-fail: if the embed page itself reports
            # dead content (streamtape-style "Video not found", nupload's
            # "File not found", etc.), bail at ~3s instead of burning the
            # full 22s capture window on a page that will never fire an
            # m3u8 request. See MAY20_DEV.md §4 for rationale.
            await asyncio.sleep(0.6)
            with suppress(Exception):
                probe = await asyncio.wait_for(
                    tab.evaluate(
                        "JSON.stringify({"
                        "t: (document.title || '').slice(0, 200),"
                        "b: (document.body ? document.body.innerText.slice(0, 400) : '')"
                        "})"
                    ),
                    timeout=2.0,
                )
                import json as _json
                try:
                    snap = _json.loads(probe) if isinstance(probe, str) else {}
                except Exception:
                    snap = {}
                combined = f"{snap.get('t', '')} {snap.get('b', '')}".lower()
                DEAD_MARKERS = (
                    "video not found",
                    "file not found",
                    "404 not found",
                    "file was deleted",
                    "video has been removed",
                    "no longer available",
                    "this video was deleted",
                    "this file was deleted",
                )
                if any(m in combined for m in DEAD_MARKERS):
                    log.info(
                        "repelisplus_dead_embed_page",
                        url=page_url[:120],
                        title_snippet=snap.get("t", "")[:80],
                    )
                    return None, {}

            # Nudge play affordances — same selectors that work in
            # patchright, just driven via nodriver's element API.
            await asyncio.sleep(0.4)
            for sel in (
                "video",
                ".jw-icon-display",
                ".vjs-big-play-button",
                "#player",
                "body",
            ):
                if captured:
                    break
                with suppress(Exception):
                    elem = await asyncio.wait_for(tab.select(sel), timeout=1.5)
                    if elem:
                        await elem.click()
                        await asyncio.sleep(0.3)
            # JS click affordance for elements that need a real mouse-down,
            # plus a keyboard Space.
            with suppress(Exception):
                await tab.evaluate("document.body && document.body.click()")
                await asyncio.sleep(0.25)
            with suppress(Exception):
                await tab.send(
                    cdp.input_.dispatch_key_event(
                        type_="keyDown", windows_virtual_key_code=32, key=" "
                    )
                )
                await asyncio.sleep(0.25)

            deadline = asyncio.get_event_loop().time() + (BROWSER_WAIT_MS / 1000)
            # Phase 1: wait for the m3u8 URL.
            while (
                not captured and asyncio.get_event_loop().time() < deadline
            ):
                await asyncio.sleep(POLL_INTERVAL_S)

            # Phase 2: once we have the m3u8, also wait briefly to see
            # if the player starts fetching .ts segments. A single .ts
            # request proves the CDN is serving this session real bytes
            # — critical signal for the validate-or-trust decision in
            # _try_provider. Bounded at 5s so we don't slow down the
            # extractor for streams where the player doesn't auto-play.
            if captured:
                proof_deadline = asyncio.get_event_loop().time() + 5.0
                while (
                    not ts_observed
                    and asyncio.get_event_loop().time() < proof_deadline
                ):
                    await asyncio.sleep(POLL_INTERVAL_S)

    except Exception as e:
        log.warning("nodriver_capture_error", url=page_url[:120], error=str(e))
        return None, {}

    # Attach the proof-of-life signal to captured_headers via a synthetic
    # `_ts_observed` key (caller checks for it). This is hacky vs.
    # changing the return type, but keeps signature compatibility with
    # the patchright path until we unify them.
    if ts_observed:
        captured_headers["_ts_observed"] = str(len(ts_observed))
        log.info(
            "repelisplus_browser_proof_of_life",
            url=page_url[:120],
            m3u8=captured[0][:120] if captured else "?",
            ts_count=len(ts_observed),
        )

    return (captured[0] if captured else None), captured_headers


async def extract_repelisplus(
    *,
    title: str,
    content_type: ContentType,
    season: int | None = None,
    episode: int | None = None,
    year: int | None = None,
    # --- Provider injection -------------------------------------------
    # Only these three steps are site-specific (search URL shape, episode
    # path shape, player-tab markup). Everything below — wrapper descent,
    # browser capture, segment validation, failure classification — operates
    # on provider wrapper URLs (uqload/dood/pelistop/...) and is identical
    # across sources, so it is shared rather than duplicated.
    #
    # Defaults keep the original repelisplus behavior for any caller that
    # doesn't inject; the API layer passes pelisplushd's implementations.
    discover=None,
    episode_url=None,
    embeds=None,
    source: str = "repelisplus",
) -> ExtractedStream:
    _ = year
    _discover = discover or discover_url
    _episode_url = episode_url or episode_url_for
    _fetch_embeds = embeds or fetch_embeds

    if content_type == "series" and (season is None or episode is None):
        raise ExtractorError(f"{source}: series needs season + episode")

    page = await _discover(title, content_type)
    if not page:
        raise ExtractorError(f"{source}: no match for {title!r}")
    target = (
        _episode_url(page, int(season or 1), int(episode or 1))
        if content_type == "series"
        else page
    )
    if not target:
        raise ExtractorError(f"{source}: couldn't derive target from {page}")

    embeds_resp = await _fetch_embeds(target)
    if not embeds_resp.embeds:
        raise ExtractorError(f"{source}: no embeds at {target}")

    # Latino-first per user preference (embeds.py already sorts).
    attempts: list[dict] = []

    for em in embeds_resp.embeds:
        outcome = await _try_provider(em.url, em.server, em.audio or "?", target)
        attempts.append(outcome)
        if outcome["status"] == "ok":
            stream = outcome["stream"]
            log.info(
                "repelisplus_extract_ok",
                title=title,
                provider=em.server,
                audio=em.audio,
                kind=stream.kind,
                url=stream.url[:140],
            )
            return stream

    # All failed. Classify the failure to give the frontend something
    # actionable. The three buckets that matter to the user:
    #   • DMCA stub — every captured m3u8 returned a tiny (<4KB) segment
    #     (typically 63 bytes). Content was takedown'd on this provider.
    #   • Geo / takedown sentinel — same shape but signaled differently
    #     (no_video / bkcdn placeholder URLs).
    #   • Anti-bot — providers never fired an m3u8 (browser_no_stream).
    saw_cdn_gated = any(
        str(a.get("status", "")).startswith("cdn_gated:") for a in attempts
    )
    saw_dmca_stub = any(
        "seg_tiny" in str(a.get("status", "")) for a in attempts
    )
    saw_geo_block = (
        any(a.get("reason", "").startswith("dead:") for a in attempts)
        or any("no_video" in str(a) or "bkcdn" in str(a) for a in attempts)
    )
    saw_dead_page = any(
        a.get("status") == "browser_no_stream" for a in attempts
    )
    log.warning(
        "repelisplus_extract_all_failed",
        title=title,
        target=target[:120],
        attempts=attempts,
        classification=(
            "cdn_gated" if saw_cdn_gated
            else "dmca_stub" if saw_dmca_stub
            else "geo_block" if saw_geo_block
            else "anti_bot" if saw_dead_page
            else "unknown"
        ),
    )
    if saw_cdn_gated:
        # Content exists (browser observed segments streaming), but the
        # CDN gates segment delivery against any non-real-Chrome
        # connection — including our backend, curl_cffi with any
        # impersonation profile, AND Cloudflare Worker edges. Empirically
        # impossible to bypass server-side (see MAY20_DEV.md §11).
        raise ExtractorError(
            f"repelisplus: content for {title!r} EXISTS but the host CDN "
            "(nupload→ibra.lat) gates segment delivery against any "
            "non-browser client. Server-side ad-free extraction won't "
            "play. Use the iframe player — your browser IS a real "
            "Chrome so the stream plays cleanly there (just with ads)."
        )
    if saw_dmca_stub:
        raise ExtractorError(
            "repelisplus: every captured stream returned a DMCA stub "
            f"(<4KB segments). Content for {title!r} appears to be "
            "taken down on the available repelisplus mirrors. Use the "
            "iframe player or try cuevana/vidfast instead."
        )
    if saw_geo_block:
        raise ExtractorError(
            "repelisplus: providers returned takedown/geo-block sentinels — "
            "try a Spanish/LATAM VPN, or use the iframe player which "
            "executes inside YOUR browser context (the only IP the CDN trusts)."
        )
    raise ExtractorError(
        f"repelisplus: all {len(attempts)} providers failed — "
        + ", ".join(f"{a['server']}({a['audio']}):{a['status']}" for a in attempts)
    )


async def _try_provider(
    wrapper_url: str, server: str, audio: str, page_url: str
) -> dict:
    """Try one provider URL end-to-end: descend wrappers, get m3u8,
    validate. Returns a dict describing the outcome."""
    try:
        resolution = await resolve_to_stream(wrapper_url)
    except Exception as e:
        return {"server": server, "audio": audio, "status": f"resolve_err:{e}"}

    if resolution.kind == "m3u8":
        ok, reason = await _validate_segment(
            resolution.url, referer=resolution.referer
        )
        if not ok:
            return {
                "server": server, "audio": audio,
                "status": f"dead:{reason}",
                "url": resolution.url[:120],
            }
        # Capture master + variant bodies for the proxy's cache, so
        # the player gets clean rewritten URLs.
        playlists_b64 = await _prefetch_playlists(
            resolution.url, referer=resolution.referer
        )
        return {
            "server": server, "audio": audio, "status": "ok",
            "stream": ExtractedStream(
                url=resolution.url,
                kind="hls" if ".m3u8" in resolution.url.lower() else "mp4",
                referer=resolution.referer,
                user_agent=DEFAULT_UA,
                cookies="",
                playlists_b64=playlists_b64,
                provider=f"repelisplus-{server}",
            ),
        }

    # Browser fallback for JS-generated streams.
    captured, headers = await _browser_capture(
        resolution.url, referer=resolution.referer
    )
    if not captured:
        return {"server": server, "audio": audio, "status": "browser_no_stream"}

    # Proof-of-life vs validation classification.
    #
    # The browser may already have fetched ≥1 .ts segment ("proof of
    # life" — the CDN trusted the browser enough to deliver real
    # bytes). Meanwhile, our backend's curl_cffi validation might get
    # a 63-byte stub for the SAME segment. This is what happens with
    # nupload's CDN (sv2.ibra.lat / sv3.ibra.lat / latlat.xyz family):
    # the CDN gates segment delivery on something we cannot replicate
    # from outside the browser (TLS impersonation verified across
    # chrome99..136, safari17..18, firefox133..135 — ALL get the stub;
    # CF Worker edge IP also gets the stub; no Origin, Referer, cookie
    # combination changes the outcome). See scripts/probe_tls.py +
    # scripts/probe_segment_gate.py for the full diagnostic trail
    # documented in MAY20_DEV.md.
    #
    # Classification matrix:
    #   curl_cffi ok  + ts_observed   → "ok"           (stream serves through our proxy)
    #   curl_cffi ok  + no ts         → "ok"           (curl path works; rare for nupload)
    #   curl_cffi 63B + ts_observed   → "cdn_gated"    (browser plays, proxy can't — iframe only)
    #   curl_cffi 63B + no ts         → "browser_dead" (genuine DMCA / no upstream)
    ts_observed_count = int(headers.pop("_ts_observed", "0") or "0")
    ok, reason = await _validate_segment(
        captured, referer=headers.get("referer", resolution.referer)
    )
    if not ok:
        # Differentiate "CDN gates our backend (but content exists)"
        # from "content is truly gone". The frontend can show a
        # specific message + suggest iframe for cdn_gated cases.
        if ts_observed_count > 0 and ("seg_tiny" in reason or "seg_ct_" in reason):
            return {
                "server": server, "audio": audio,
                "status": f"cdn_gated:{reason}",
                "url": captured[:120],
                "ts_observed": ts_observed_count,
            }
        return {
            "server": server, "audio": audio,
            "status": f"browser_dead:{reason}",
            "url": captured[:120],
        }

    playlists_b64 = await _prefetch_playlists(
        captured, referer=headers.get("referer", resolution.referer)
    )
    return {
        "server": server, "audio": audio, "status": "ok",
        "stream": ExtractedStream(
            url=captured,
            kind="hls" if ".m3u8" in captured.lower() else "mp4",
            referer=headers.get("referer", resolution.referer),
            user_agent=headers.get("user-agent", DEFAULT_UA),
            cookies="",
            playlists_b64=playlists_b64,
            provider=f"repelisplus-{server}",
        ),
    }


async def _prefetch_playlists(
    m3u8_url: str, *, referer: str
) -> dict[str, str]:
    """Fetch master + ALL variant m3u8 bodies in parallel and base64-
    encode them for the proxy cache.

    Why ALL variants (not just the first): the proxy's `_rewrite_playlist`
    filters variant refs in the master against `cached_paths` — any
    variant whose body we didn't capture gets DROPPED from the
    rewritten master. If we only cache the first variant, the player
    sees ONE quality option (typically the lowest, since CDN masters
    are usually ordered low → high bandwidth). The user then can't
    pick 480p/720p in the quality menu even though they're upstream.

    Fetching all variants adds ~1–2s to extract on a cache miss (3–4
    parallel HTTP calls each ~300ms via curl_cffi). Worth it for the
    full quality picker. Also handles single-use signed tokens
    (waaw / latlat sometimes bake them in) by capturing while the
    token is still warm.
    """
    out: dict[str, str] = {}
    try:
        master = await http_get(m3u8_url, referer=referer, needs_cf=False)
        if master.status_code != 200 or "#EXTM3U" not in master.text:
            return out
        out[m3u8_url] = base64.b64encode(master.content).decode("ascii")
        if "#EXT-X-STREAM-INF" not in master.text:
            return out

        # Collect every nested .m3u8 reference (variants + iframe-only
        # tracks). iframe playlists are tiny but the player asks for
        # them too — caching avoids a cold-fetch latency spike when
        # the user scrubs.
        nested: list[str] = []
        for line in master.text.splitlines():
            s = line.strip()
            if not s:
                continue
            cand: str | None = None
            if s.startswith("#") and ".m3u8" in s and 'URI="' in s:
                cand = s.split('URI="', 1)[1].split('"', 1)[0]
            elif not s.startswith("#") and ".m3u8" in s:
                cand = s
            if not cand:
                continue
            abs_url = cand if cand.startswith("http") else urljoin(m3u8_url, cand)
            if abs_url not in out and abs_url not in nested:
                nested.append(abs_url)

        async def _fetch_one(u: str) -> tuple[str, bytes | None]:
            try:
                r = await http_get(u, referer=referer, needs_cf=False)
                if r.status_code == 200 and "#EXTM3U" in r.text:
                    return u, r.content
            except Exception:
                pass
            return u, None

        results = await asyncio.gather(
            *(_fetch_one(u) for u in nested), return_exceptions=False
        )
        for u, body in results:
            if body is not None:
                out[u] = base64.b64encode(body).decode("ascii")
    except Exception as e:
        log.warning("repelisplus_prefetch_err", url=m3u8_url[:120], error=str(e))
    return out
