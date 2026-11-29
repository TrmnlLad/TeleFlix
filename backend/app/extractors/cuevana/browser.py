"""Browser-driven extraction (patchright).

ALL providers route through this. The strategy is uniformly:

    patchright.goto(provider /e/{id} URL) → player auto-loads → m3u8
    request → our request listener captures URL + body + cookies.

Cuevana wraps movie embeds through `doo.lat/fakeplayer.php?h=...` —
those need one extra step: we navigate doo.lat briefly so its JS
injects the actual provider iframe, capture that iframe's `src` from
our network listener (it's a streamwish.to/voe.sx/etc. URL), then
re-navigate the page to that provider URL DIRECTLY. From that point
on the flow is identical to series embeds (which already come as
direct provider URLs). doo.lat becomes a decoder, not a player.

Ad popups (window.open + target=_blank) are disarmed at the browser
context level (see browser_pool.add_init_script) so nothing visibly
flashes during the doo.lat hop.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
from typing import Any
from urllib.parse import urljoin

from app.extractors import browser_pool
from app.logging_config import get_logger

from .base import DEFAULT_UA, ExtractedStream, ExtractorError

log = get_logger(__name__)

# Ad/tracker assets that show up in the network capture as real .mp4/.m3u8
# requests. The capture takes the FIRST media URL it sees, and on voe the first
# one is a cam-site promo clip — that is how /repelisplus/resolve returned
# HTTP 200 with `cdn.redgarto.com/sb/notifications/cams/bongacams/...` as the
# "stream": a valid mp4 that is simply not the episode.
#
# Matched against the full lowercased URL. Keep these specific to ad plumbing —
# a token that also appears in legitimate CDN paths would silently drop real
# streams, which is far worse than letting one ad through.
_AD_URL_MARKERS: tuple[str, ...] = (
    "bongacams",
    "stripchat",
    "chaturbate",
    "/notifications/cams/",
    "/sb/notifications/",
    "popads",
    "popcash",
    "adsco.re",
    "doubleclick",
    "googlesyndication",
    "/advertisement",
    "/adserve",
    "exoclick",
    "juicyads",
    "trafficjunky",
)


def _is_ad_asset(url: str) -> bool:
    """True when a captured media URL is an ad/promo rather than the title."""
    lo = (url or "").lower()
    return any(marker in lo for marker in _AD_URL_MARKERS)


def _drop_ads(urls: list[str], *, provider: str, kind: str) -> list[str]:
    """Filter ad assets out of a capture list, logging what was dropped."""
    kept = [u for u in urls if not _is_ad_asset(u)]
    dropped = len(urls) - len(kept)
    if dropped:
        log.info(
            "cuevana_capture_ad_assets_dropped",
            provider=provider,
            kind=kind,
            dropped=dropped,
            kept=len(kept),
        )
    return kept


NAV_TIMEOUT_MS = 30_000
# Direct provider URLs (streamwish.to/e/..., voe.sx/e/...) load fast.
STREAM_WAIT_MS_DIRECT = 22_000
# doo.lat wraps movies behind a forced ad pre-roll (~10-20s) before
# it unblocks the actual provider iframe — bump the wait so we catch
# the post-ad m3u8 instead of timing out on the placeholder ad video.
STREAM_WAIT_MS_DOOLAT = 40_000
STREAM_WAIT_MS_PAGE = 45_000
POLL_INTERVAL_S = 0.4

# Cloudflare Turnstile challenge wait. Provider embeds (playmogo.com /
# doodstream's CF-fronted rotations, recently filemoon mirrors, etc.)
# sit behind `challenges.cloudflare.com` when a stream's traffic
# pattern triggers a challenge. The interstitial is JS proof-of-work +
# Turnstile; nodriver/patchright (stealth Chrome) CAN solve it, but
# the solve itself takes 8-25s before the page redirects to the real
# embed. With the default 22s capture window, we sit on the CF page
# the whole time and bail with "no .m3u8/.mp4 captured". Bumping the
# wait to 60s gives ~35-50s of post-challenge headroom for the player
# init + m3u8 request — empirically enough on every CF-fronted embed
# we've encountered. Triggered only when we positively detect a
# challenge; non-CF embeds keep the 22s fast-path.
CF_CHALLENGE_TOTAL_WAIT_MS = 60_000

# Hostnames we recognize as an underlying provider page when we see one
# being requested from inside doo.lat's wrapper. These are the providers
# cuevana actually uses (and aliases we've observed in the wild).
PROVIDER_HOSTS = (
    "streamwish.to",
    "swhoi.com",
    "strwish.com",
    "hglink.to",
    "doodstream.com",
    "dood.la",
    "dood.cx",
    "d000d.com",
    "dooodster.com",
    "playmogo.com",
    "streamtape.com",
    "filemoon.sx",
    "filemoon.to",
    "bysejikuar.com",
    "vidhide.com",
    "vidhidepre.com",
    "vidhidefree.com",
    "filelions.to",
    "voe.sx",
    "voe-network.net",
    "voe-unblock.com",
    "waaw.to",
    "vimeos.net",
)


def _looks_like_cf_challenge(title: str, body_text: str) -> bool:
    """True if the page is the Cloudflare interstitial. Markers:

    - Page title is the canonical 'Just a moment...' (set on every CF
      Turnstile/CF-managed challenge).
    - Body mentions Cloudflare's challenge bundle by host.
    - Body has the 'Enable JavaScript and cookies to continue' fallback
      copy CF embeds via <noscript>.

    Conservative: any single marker is enough — false positives just
    extend the wait by an inert ~30s on an already-failing page, which
    is cheaper than missing a CF-fronted embed and falling through to
    the next provider that doesn't even have the episode.
    """
    t = (title or "").strip().lower()
    b = (body_text or "").strip().lower()
    if t == "just a moment..." or t.startswith("just a moment"):
        return True
    if "challenges.cloudflare.com" in b:
        return True
    if "enable javascript and cookies to continue" in b:
        return True
    if "cf-chl-" in b or "__cf_chl_" in b:
        return True
    return False


def _is_provider_embed_url(url: str) -> bool:
    """True if the URL is a provider's /e/{id} embed page.

    CRITICAL: host check uses urlsplit().netloc — substring matching
    on the full URL falsely caught ad-tracker URLs that had a provider
    host inside the query string (e.g. `e.dtscout.com/e/?...j=voe.sx/`).
    """
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not any(host == h or host.endswith("." + h) or host == h for h in PROVIDER_HOSTS):
        # Also accept a bare hostname match (some providers are
        # listed with apex domains we should match exactly).
        if not any(host.endswith(h) for h in PROVIDER_HOSTS):
            return False
    return any(
        pat in parsed.path
        for pat in ("/e/", "/v/", "/f/", "/embed-", "/embed/")
    )


PLAY_SELECTORS = (
    "video",
    "button[aria-label*='play' i]",
    "button[title*='play' i]",
    "img[src*='play']",
    "#container",
    ".jw-icon-display",
    ".vjs-big-play-button",
    ".plyr__control--overlaid",
    ".play-button",
    "#player",
    "body",
)


def _is_stream_url(url: str, provider: str = "") -> bool:
    """Heuristic: the URL points at a video manifest/segment file
    AND is from a real provider (not doo.lat's pre-roll ad video).

    doo.lat plays `doo.lat/public/video.mp4` (or similar) as a forced
    ad-pre-roll before unblocking the real provider iframe. Without
    filtering, our `first .m3u8/.mp4 wins` capture grabs the ad mp4
    and we end up serving an animated doo.lat logo as the movie.

    Provider-specific signatures: doodstream's actual mp4 URLs have NO
    `.mp4` extension in the path (e.g.
    `https://s822nfg.cloudatacdn.com/{long}/{random}~{random}?token={k}&expiry={ms}`).
    Without a provider-aware match the capture filter rejects them and
    the browser path waits the full STREAM_WAIT_MS_DIRECT for nothing.
    For doodstream we accept any URL with both `token=` and `expiry=`
    query params on a `cloudatacdn.com` / `dood`-class host — that's
    doodstream's CDN signature regardless of path extension.
    """
    lower = url.lower()
    path = lower.split("?", 1)[0]
    if "doo.lat/public/" in lower or "doo.lat/static/" in lower:
        return False
    if "doo.lat/fakeplayer" in lower:
        # the wrapper page itself, never a stream
        return False
    if (
        path.endswith(".m3u8")
        or path.endswith(".mp4")
        or "/master.m3u8" in path
        or "/playlist.m3u8" in path
    ):
        return True
    # Doodstream-specific: token+expiry signed URL on a CDN host. The
    # path ends in a random alphanumeric token (no extension) so the
    # generic suffix check above misses it.
    if provider == "doodstream":
        from urllib.parse import urlsplit

        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower()
        query = (parsed.query or "").lower()
        is_dood_cdn = (
            "cloudatacdn.com" in host
            or "doodcdn" in host
            or ".dood." in host
            or host.startswith("dood.")
            or "d000d" in host
        )
        if is_dood_cdn and "token=" in query and "expiry=" in query:
            return True
    return False


async def extract_via_browser(
    *,
    url: str,
    provider: str,
    referer: str,
    is_page: bool = False,
) -> ExtractedStream:
    """Dispatch: nodriver primary + patchright fallback.

    When `TELEFLIX_USE_NODRIVER=1`, try nodriver first — it bypasses
    adsco.re/datadome-class detection that patchright fails on
    (bysejikuar.com / streamwish JS-challenge variants etc.). If
    nodriver fails for any reason, fall back to the patchright path
    so we never regress below what already worked.
    """
    # nodriver doesn't have the doo.lat decode + cuevana-page special-
    # casing built in (is_page=True). For those legacy paths, go
    # straight to patchright. Direct provider URLs (the 99% case)
    # try nodriver first.
    from app.extractors import browser_pool_nodriver

    if browser_pool_nodriver.is_enabled() and not is_page:
        try:
            stream = await _extract_via_nodriver(
                url=url, provider=provider, referer=referer
            )
            return stream
        except Exception as e:
            log.info(
                "cuevana_nodriver_fallback_to_patchright",
                provider=provider,
                url=url[:120],
                error=str(e)[:160],
            )
            # Fall through to patchright.

    return await _extract_via_patchright(
        url=url, provider=provider, referer=referer, is_page=is_page
    )


async def _slurp_playlists_via_new_tab(
    *, master_url: str, provider: str
) -> dict[str, str]:
    """Open a fresh tab → navigate to `master_url` → read body via
    get_content. Recurse into variant references found in the master,
    fetching each variant body the same way.

    This is the workaround for the iframe-target body-capture problem:
    direct navigation bypasses both CORS (no XHR) and target isolation
    (the new tab IS the main frame). The signed token in the captured
    URL is still warm (we're using it seconds after the player did).
    """
    from app.extractors import browser_pool_nodriver

    result: dict[str, str] = {}
    seen: set[str] = set()
    queue: list[str] = [master_url]

    base_browser = await browser_pool_nodriver._ensure_browser()  # type: ignore[attr-defined]

    while queue:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        body: str | None = None
        new_tab = None
        try:
            new_tab = await asyncio.wait_for(
                base_browser.get(url, new_tab=True), timeout=8.0
            )
            # Chrome renders an m3u8 as plain text in a <pre> wrapper;
            # innerText of the body has the raw playlist.
            await asyncio.sleep(0.7)
            with suppress(Exception):
                body = await asyncio.wait_for(
                    new_tab.evaluate(
                        "document.body ? document.body.innerText : ''"
                    ),
                    timeout=3.0,
                )
            # Fallback: full HTML (in case innerText returned empty
            # because Chrome wrapped non-rendered content elsewhere).
            if not body or "#EXTM3U" not in body:
                with suppress(Exception):
                    raw_html = await asyncio.wait_for(
                        new_tab.get_content(), timeout=3.0
                    )
                if raw_html and "#EXTM3U" in raw_html:
                    # Strip the <pre> wrapper Chrome adds for text/* docs.
                    import re as _re
                    match = _re.search(
                        r"#EXTM3U.*?(?=</)", raw_html, _re.DOTALL
                    )
                    if match:
                        body = match.group(0)
        except Exception as e:
            log.debug(
                "cuevana_nodriver_new_tab_fetch_failed",
                provider=provider,
                url=url[:120],
                error=str(e)[:140],
            )
        finally:
            if new_tab is not None:
                with suppress(Exception):
                    await asyncio.wait_for(new_tab.close(), timeout=3.0)
        if not body or "#EXTM3U" not in body:
            continue
        result[url] = body
        # Parse out nested m3u8 references and queue them.
        base_dir = url.rsplit("/", 1)[0] + "/"
        for raw_line in body.splitlines():
            s = raw_line.strip()
            if not s:
                continue
            candidate: str | None = None
            if s.startswith("#") and ".m3u8" in s and 'URI="' in s:
                candidate = s.split('URI="', 1)[1].split('"', 1)[0]
            elif not s.startswith("#") and ".m3u8" in s:
                candidate = s
            if not candidate:
                continue
            absolute = candidate if candidate.startswith("http") else urljoin(base_dir, candidate)
            if absolute not in seen:
                queue.append(absolute)

    log.info(
        "cuevana_nodriver_new_tab_playlist_capture",
        provider=provider,
        captured=len(result),
        bytes_total=sum(len(b) for b in result.values()),
    )
    return result


async def _extract_via_nodriver(
    *,
    url: str,
    provider: str,
    referer: str,
) -> ExtractedStream:
    """nodriver capture — stealth Chrome via raw CDP.

    Captures BOTH the stream URL (via CDP `RequestWillBeSent`) AND the
    response BODIES of every m3u8 the player walks (via an in-page
    `fetch()` after capture, mirroring patchright's prefetch step).

    Why bodies matter: provider CDNs (streamwish/cdn-centaurus/etc.)
    sign each playlist URL with a short-lived single-use token. By the
    time the user's downstream player hits our proxy and the proxy
    refetches the master via curl_cffi, the token may have expired or
    been consumed — the proxy then returns 4xx and the player stalls
    forever on "Loading stream…". Pre-fetching the playlist bodies at
    extract time (from inside Chrome's network context, while tokens
    are still warm) sidesteps this entirely: the proxy serves bodies
    from cache and never re-validates against the CDN.

    This was the root cause of the post-nodriver-rollout regression
    where "stuck on Loading stream" replaced the previously-working
    patchright flow."""
    try:
        import nodriver as uc  # noqa: F401 — import-check
        from nodriver import cdp
    except ImportError as e:
        raise ExtractorError(f"nodriver_unavailable: {e}") from e

    from app.extractors import browser_pool_nodriver

    captured_m3u8: list[str] = []
    captured_mp4: list[str] = []
    captured_headers: dict[str, str] = {}
    # Populated by the in-page fetch step below; declared at function
    # scope so the post-extraction code (outside the `async with`
    # block) can read it without a NameError on the no-capture path.
    playlists_via_inpage_fetch: dict[str, str] = {}

    def _snap_headers(req: Any) -> None:
        if captured_headers:
            return
        with suppress(Exception):
            h = req.headers or {}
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

    def on_req_will_be_sent(event: Any) -> None:
        with suppress(Exception):
            req = event.request
            u = req.url
            if not _is_stream_url(u, provider):
                return
            p = u.lower().split("?", 1)[0]
            if ".m3u8" in p and not captured_m3u8:
                captured_m3u8.append(u)
                _snap_headers(req)
            elif p.endswith(".mp4") and not captured_mp4:
                captured_mp4.append(u)
                _snap_headers(req)
            elif provider == "doodstream" and not captured_mp4:
                # Doodstream signed CDN URL — no .mp4 extension; bucket
                # as mp4 since that's what the stream is.
                captured_mp4.append(u)
                _snap_headers(req)

    async with browser_pool_nodriver.lease_tab() as tab:
        await tab.send(cdp.network.enable())
        tab.add_handler(cdp.network.RequestWillBeSent, on_req_will_be_sent)

        # Set Referer + UA via CDP so every nested-frame request inherits.
        with suppress(Exception):
            await tab.send(
                cdp.network.set_extra_http_headers(
                    headers=cdp.network.Headers(
                        {"Referer": referer, "User-Agent": DEFAULT_UA}
                    )
                )
            )

        try:
            await asyncio.wait_for(
                tab.get(url), timeout=NAV_TIMEOUT_MS / 1000
            )
        except Exception as e:
            raise ExtractorError(f"nodriver_nav_failed: {e}") from e

        # Fast-fail dead embeds. Streamtape (and friends) return a
        # full HTML page with "Video not found" / "deleted" when the
        # source has been DMCA'd or the ID rotated. Without this
        # probe we'd burn the full 22s capture window on a page that
        # is never going to fetch an m3u8.
        await asyncio.sleep(0.6)  # let the DOM render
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
            )
            if any(m in combined for m in DEAD_MARKERS):
                raise ExtractorError(
                    f"{provider}: embed page reports dead content "
                    f"(title={snap.get('t', '')[:80]!r})"
                )

        # Cloudflare Turnstile/managed-challenge detection. If the
        # current document is the CF interstitial, we need to wait for
        # the stealth Chrome to solve the challenge (8-25s typically)
        # before the real embed loads. The deadline below uses
        # CF_CHALLENGE_TOTAL_WAIT_MS instead of the 22s default, and we
        # re-poll the document state to detect when the player JS
        # eventually renders. Without this, the capture loop sits on
        # the CF page for 22s and bails — even though nodriver was
        # actually solving the challenge in the background.
        cf_challenge_detected = False
        with suppress(Exception):
            cf_probe = await asyncio.wait_for(
                tab.evaluate(
                    "JSON.stringify({"
                    "t: (document.title || '').slice(0, 200),"
                    "b: (document.body ? document.body.innerText.slice(0, 600) : ''),"
                    "h: (document.documentElement ? document.documentElement.outerHTML.slice(0, 4000) : '')"
                    "})"
                ),
                timeout=2.0,
            )
            import json as _json2
            try:
                snap2 = _json2.loads(cf_probe) if isinstance(cf_probe, str) else {}
            except Exception:
                snap2 = {}
            cf_title = snap2.get("t", "")
            cf_body = snap2.get("b", "")
            cf_html_head = snap2.get("h", "")
            # Title/body detect first; HTML head is a defense for the
            # case where document.body hasn't filled in yet but the
            # CF challenge bundle is already in <head>.
            if _looks_like_cf_challenge(cf_title, cf_body) or _looks_like_cf_challenge(
                cf_title, cf_html_head
            ):
                cf_challenge_detected = True
                log.info(
                    "cuevana_cf_challenge_detected",
                    provider=provider,
                    url=url[:120],
                    title=cf_title[:80],
                )

        # Nudge play affordances — nodriver element API.
        await asyncio.sleep(0.4)
        for sel in (
            "video",
            ".jw-icon-display",
            ".vjs-big-play-button",
            "#player",
            "body",
        ):
            if captured_m3u8:
                break
            with suppress(Exception):
                elem = await asyncio.wait_for(tab.select(sel), timeout=1.5)
                if elem:
                    await elem.click()
                    await asyncio.sleep(0.3)
        with suppress(Exception):
            await tab.evaluate("document.body && document.body.click()")
            await asyncio.sleep(0.25)
        with suppress(Exception):
            await tab.send(
                cdp.input_.dispatch_key_event(
                    type_="keyDown",
                    windows_virtual_key_code=32,
                    key=" ",
                )
            )

        stream_wait_ms = (
            CF_CHALLENGE_TOTAL_WAIT_MS if cf_challenge_detected else STREAM_WAIT_MS_DIRECT
        )
        deadline = asyncio.get_event_loop().time() + (stream_wait_ms / 1000)
        while (
            not captured_m3u8
            and not captured_mp4
            and asyncio.get_event_loop().time() < deadline
        ):
            await asyncio.sleep(POLL_INTERVAL_S)

        # In-page fetch to slurp playlist bodies via CORS. The page
        # context is `streamwish.to/e/...` (or provider equivalent);
        # the m3u8 lives on cdn-centaurus.com. Most cuevana CDNs send
        # `Access-Control-Allow-Origin: *` on .m3u8 responses (this is
        # what allows third-party embedders to use them), so a same-
        # tab fetch reads the body cleanly. We seed with the captured
        # URL, parse out variant references from the master, recurse.
        if captured_m3u8:
            import json as _json

            seed_url = captured_m3u8[0]
            js_expr = (
                "(async () => {\n"
                f"  const seedUrl = {_json.dumps(seed_url)};\n"
                "  const out = {};\n"
                "  const queue = [seedUrl];\n"
                "  const seen = new Set();\n"
                "  while (queue.length) {\n"
                "    const u = queue.shift();\n"
                "    if (seen.has(u)) continue;\n"
                "    seen.add(u);\n"
                "    let text = null;\n"
                "    try {\n"
                "      const r = await fetch(u, {credentials: 'include', cache: 'force-cache'});\n"
                "      if (r.ok) text = await r.text();\n"
                "    } catch (e) {}\n"
                "    if (!text) {\n"
                "      try {\n"
                "        const r2 = await fetch(u, {credentials: 'include'});\n"
                "        if (r2.ok) text = await r2.text();\n"
                "      } catch (e) {}\n"
                "    }\n"
                "    if (!text || text.indexOf('#EXTM3U') < 0) continue;\n"
                "    out[u] = text;\n"
                "    for (const raw of text.split(/\\r?\\n/)) {\n"
                "      const s = raw.trim();\n"
                "      if (!s) continue;\n"
                "      let cand = null;\n"
                "      if (s.startsWith('#') && s.indexOf('.m3u8') >= 0 && s.indexOf('URI=\"') >= 0) {\n"
                "        cand = s.split('URI=\"')[1].split('\"')[0];\n"
                "      } else if (!s.startsWith('#') && s.indexOf('.m3u8') >= 0) {\n"
                "        cand = s;\n"
                "      }\n"
                "      if (!cand) continue;\n"
                "      const abs = cand.startsWith('http') ? cand : new URL(cand, u).href;\n"
                "      if (!seen.has(abs)) queue.push(abs);\n"
                "    }\n"
                "  }\n"
                "  return JSON.stringify(out);\n"
                "})()"
            )
            try:
                fetched_str = await asyncio.wait_for(
                    tab.evaluate(js_expr, await_promise=True),
                    timeout=12.0,
                )
                if isinstance(fetched_str, str) and fetched_str:
                    try:
                        decoded = _json.loads(fetched_str)
                        if isinstance(decoded, dict):
                            for k, v in decoded.items():
                                if isinstance(k, str) and isinstance(v, str):
                                    playlists_via_inpage_fetch[k] = v
                    except Exception:
                        pass
            except Exception as e:
                log.warning(
                    "cuevana_nodriver_inpage_fetch_failed",
                    provider=provider,
                    error=str(e)[:140],
                )

        # Cookies for the captured URL — passed to the proxy for
        # CDNs that gate on session state.
        cookies_str = ""
        winner = (
            captured_m3u8[0]
            if captured_m3u8
            else (captured_mp4[0] if captured_mp4 else None)
        )
        if winner:
            with suppress(Exception):
                resp = await tab.send(cdp.network.get_cookies(urls=[winner]))
                cookie_list = (
                    resp.get("cookies", [])
                    if isinstance(resp, dict)
                    else getattr(resp, "cookies", [])
                )
                pairs = []
                for c in cookie_list:
                    name = getattr(c, "name", None) or (
                        c.get("name") if isinstance(c, dict) else None
                    )
                    value = getattr(c, "value", None) or (
                        c.get("value") if isinstance(c, dict) else None
                    )
                    if name and value is not None:
                        pairs.append(f"{name}={value}")
                cookies_str = "; ".join(pairs)

    # --- Playlist body capture ---
    #
    # We can't read response bodies via CDP because Chrome scopes
    # request IDs per-target, and the player's m3u8 fetches happen in
    # an iframe target separate from our main session. Workaround:
    # after extraction completes (but before releasing the lease), run
    # an in-page `fetch()` on every m3u8 URL we observed. Cuevana CDNs
    # (cdn-centaurus, playnixes, etc.) ship `Access-Control-Allow-
    # Origin: *` on .m3u8 responses to allow third-party players to
    # embed them, which is exactly the CORS context we need.
    #
    # If the CDN doesn't send wildcard ACAO, the fetch fails and the
    # proxy falls back to a server-side curl_cffi refetch using the
    # captured token (also valid, just slower per-request).
    captured_playlists: dict[str, str] = playlists_via_inpage_fetch
    if captured_playlists:
        log.info(
            "cuevana_nodriver_inpage_fetch_capture",
            provider=provider,
            captured=len(captured_playlists),
            bytes_total=sum(len(b) for b in captured_playlists.values()),
        )

    captured_m3u8 = _drop_ads(captured_m3u8, provider=provider, kind="m3u8")
    captured_mp4 = _drop_ads(captured_mp4, provider=provider, kind="mp4")

    if not captured_m3u8 and not captured_mp4:
        raise ExtractorError(
            f"{provider}: nodriver captured no .m3u8/.mp4 in {stream_wait_ms}ms"
            + (" (after CF challenge wait)" if cf_challenge_detected else "")
        )

    chosen = captured_m3u8[0] if captured_m3u8 else captured_mp4[0]
    kind = "hls" if ".m3u8" in chosen.lower() else "mp4"

    # An HLS capture with ZERO pre-fetched playlist bodies is a dead
    # result, not a slow one. The comment above assumes the proxy can
    # refetch server-side with the captured token — that assumption does
    # NOT hold for playnixes/streamwish: those master+variant tokens are
    # single-use and IP-bound, so the refetch gets 403 (verified
    # 2026-07-22, including from Cloudflare edge IPs via our Worker) or is
    # dropped outright by the datacenter-IP block.
    #
    # Returning "ok" here is what produced a player stuck forever on
    # "loading stream": resolve succeeded, the UI started playback, and
    # every playlist fetch then 502'd. Failing instead hands off to the
    # patchright fallback, which does capture bodies.
    #
    # mp4 is deliberately exempt — there is no playlist to pre-cache and
    # the proxy range-streams the file directly, which works.
    if kind == "hls" and not captured_playlists:
        if captured_mp4:
            # A direct mp4 beats an HLS token we can't use.
            chosen = captured_mp4[0]
            kind = "mp4"
            log.info(
                "cuevana_nodriver_hls_bodyless_using_mp4",
                provider=provider,
                url=chosen[:140],
            )
        else:
            raise ExtractorError(
                f"{provider}: nodriver captured an HLS URL but no playlist "
                f"bodies (in-page fetch blocked); the token is single-use so a "
                f"server-side refetch would 403 — falling back"
            )

    actual_referer = captured_headers.get("referer", referer)
    actual_ua = captured_headers.get("user-agent", DEFAULT_UA)
    playlists_b64 = {
        u: base64.b64encode(body.encode("utf-8", errors="ignore")).decode("ascii")
        for u, body in captured_playlists.items()
    }
    log.info(
        "cuevana_nodriver_extract_ok",
        provider=provider,
        kind=kind,
        url=chosen[:140],
        cookie_count=cookies_str.count(";") + 1 if cookies_str else 0,
        playlist_count=len(playlists_b64),
        total_playlist_bytes=sum(len(b) for b in captured_playlists.values()),
    )
    return ExtractedStream(
        url=chosen,
        kind=kind,
        referer=actual_referer,
        user_agent=actual_ua,
        cookies=cookies_str,
        playlists_b64=playlists_b64,
        provider=provider,
    )


async def _extract_via_patchright(
    *,
    url: str,
    provider: str,
    referer: str,
    is_page: bool = False,
) -> ExtractedStream:
    """Open `url` in patchright; capture the first stream URL its player
    requests, plus all m3u8 bodies + cookies for the proxy.

    `is_page=True` is a legacy escape hatch for navigating cuevana
    title pages directly. The default doo.lat → direct-provider hop
    obsoletes it for movies, but we keep the flag for opt-in callers
    that want deep-chain extraction (e.g. emergency fallback).
    """
    is_doolat = "doo.lat/fakeplayer" in url and not is_page
    if is_page:
        stream_wait_ms = STREAM_WAIT_MS_PAGE
    elif is_doolat:
        stream_wait_ms = STREAM_WAIT_MS_DOOLAT
    else:
        stream_wait_ms = STREAM_WAIT_MS_DIRECT

    # Bucket captures by kind. We STRONGLY prefer m3u8 — provider
    # streams (streamwish/voe/filemoon/vidhide) are HLS. mp4 captures
    # are dominated by ad pre-rolls (doo.lat) and short videos; only
    # legitimate mp4 stream is doodstream's direct mp4. Wait for m3u8
    # first; fall back to mp4 only after the m3u8 wait expires.
    captured_m3u8: list[str] = []
    captured_mp4: list[str] = []
    captured_headers: dict[str, str] = {}
    captured_playlists: dict[str, bytes] = {}

    def _snapshot_headers(req: Any) -> None:
        # Record the request headers for the FIRST capture only —
        # subsequent same-kind requests inherit the same auth context.
        if captured_headers:
            return
        with suppress(Exception):
            headers = req.headers
            for h in (
                "accept",
                "accept-language",
                "origin",
                "referer",
                "user-agent",
                "sec-fetch-dest",
                "sec-fetch-mode",
                "sec-fetch-site",
            ):
                v = headers.get(h)
                if v:
                    captured_headers[h] = v

    async with browser_pool.lease_page() as page:
        def on_request(req: Any) -> None:
            with suppress(Exception):
                u = req.url
                if not _is_stream_url(u, provider):
                    return
                lower_path = u.lower().split("?", 1)[0]
                if ".m3u8" in lower_path:
                    if not captured_m3u8:
                        captured_m3u8.append(u)
                        _snapshot_headers(req)
                elif lower_path.endswith(".mp4"):
                    if not captured_mp4:
                        captured_mp4.append(u)
                        # Only adopt mp4 headers if we don't already
                        # have m3u8 headers — m3u8 is the canonical.
                        _snapshot_headers(req)
                elif provider == "doodstream":
                    # Doodstream signed CDN URL — no .mp4 extension;
                    # the generic suffix check above doesn't catch it.
                    # Bucket as mp4 since that's the stream kind.
                    if not captured_mp4:
                        captured_mp4.append(u)
                        _snapshot_headers(req)

        async def on_response(resp: Any) -> None:
            with suppress(Exception):
                u = resp.url
                if (
                    ".m3u8" in u.lower()
                    and resp.status == 200
                    and u not in captured_playlists
                ):
                    body = await resp.body()
                    if isinstance(body, bytes) and body:
                        captured_playlists[u] = body

        page.on("request", on_request)
        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        # Only set UA via extra headers — Referer is passed via
        # `page.goto(referer=...)` and patchright rejects both
        # together with "referer is already specified".
        with suppress(Exception):
            await page.set_extra_http_headers({"User-Agent": DEFAULT_UA})

        loop = asyncio.get_event_loop()

        # Single navigation — straight to whatever URL we got. The
        # browser-context init script disarms window.open + target=_blank
        # so doo.lat's popup ads never paint. For doo.lat URLs we
        # then click play through the ad and wait for the real
        # provider iframe to load (its m3u8 request lands in our
        # network listener regardless of which frame originated it).
        try:
            await page.goto(
                url,
                referer=referer,
                wait_until="domcontentloaded",
                timeout=NAV_TIMEOUT_MS,
            )
        except Exception as e:
            log.warning(
                "cuevana_browser_nav_failed",
                provider=provider,
                is_doolat=is_doolat,
                error=str(e),
            )

        # --- Phase 2: m3u8 capture (prefer m3u8, fall back to mp4) ---
        # Cloudflare Turnstile probe — same as nodriver. If the current
        # document is the CF interstitial, extend the capture window to
        # CF_CHALLENGE_TOTAL_WAIT_MS so the stealth Chrome has time to
        # solve the challenge and load the real embed.
        cf_challenge_detected = False
        with suppress(Exception):
            cf_title = await asyncio.wait_for(
                page.title(), timeout=2.0
            )
            cf_body = await asyncio.wait_for(
                page.evaluate(
                    "(document.body ? document.body.innerText.slice(0, 600) : '') + "
                    "(document.documentElement ? document.documentElement.outerHTML.slice(0, 4000) : '')"
                ),
                timeout=2.0,
            )
            if _looks_like_cf_challenge(cf_title or "", cf_body or ""):
                cf_challenge_detected = True
                stream_wait_ms = CF_CHALLENGE_TOTAL_WAIT_MS
                log.info(
                    "cuevana_cf_challenge_detected_patchright",
                    provider=provider,
                    url=url[:120],
                    title=(cf_title or "")[:80],
                )
        deadline = loop.time() + stream_wait_ms / 1000

        def have_any() -> bool:
            return bool(captured_m3u8 or captured_mp4)

        # Nudge play affordances + viewport center click + keypress.
        await asyncio.sleep(1.0)
        for sel in PLAY_SELECTORS:
            if captured_m3u8:
                break
            with suppress(Exception):
                await page.click(sel, force=True, timeout=250)
                await asyncio.sleep(0.3)
        if not have_any():
            with suppress(Exception):
                vp = page.viewport_size or {"width": 1280, "height": 720}
                await page.mouse.click(vp["width"] // 2, vp["height"] // 2)
                await asyncio.sleep(0.4)
        if not have_any():
            with suppress(Exception):
                await page.keyboard.press("Space")
                await asyncio.sleep(0.3)
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.3)
                await page.keyboard.press("k")
                await asyncio.sleep(0.3)
        if is_page and not have_any():
            with suppress(Exception):
                await page.evaluate(
                    "window.scrollTo(0, document.body.scrollHeight * 0.4)"
                )
                await asyncio.sleep(0.4)

        # Wait the full window for m3u8. doo.lat plays an ad mp4
        # FIRST and unblocks the real provider iframe AFTER the ad
        # — exiting early on the mp4 would give us the ad. Stay in
        # the loop until either we have an m3u8 or the window expires.
        while not captured_m3u8 and loop.time() < deadline:
            await asyncio.sleep(POLL_INTERVAL_S)

        # Settle + prefetch other variants the provider's player
        # didn't pick.
        if captured_m3u8 or captured_mp4:
            extended_deadline = loop.time() + 5.0
            while loop.time() < extended_deadline:
                await asyncio.sleep(0.3)
            to_prefetch: list[str] = []
            for master_url, master_body in list(captured_playlists.items()):
                try:
                    text = master_body.decode("utf-8", errors="ignore")
                except Exception:
                    continue
                base_dir = master_url.rsplit("/", 1)[0] + "/"
                for line in text.splitlines():
                    s = line.strip()
                    if not s:
                        continue
                    if s.startswith("#") and ".m3u8" in s and 'URI="' in s:
                        with suppress(Exception):
                            u = s.split('URI="', 1)[1].split('"', 1)[0]
                            resolved = u if u.startswith("http") else urljoin(base_dir, u)
                            if resolved not in captured_playlists:
                                to_prefetch.append(resolved)
                        continue
                    if s.startswith("#"):
                        continue
                    if ".m3u8" in s:
                        resolved = s if s.startswith("http") else urljoin(base_dir, s)
                        if resolved not in captured_playlists:
                            to_prefetch.append(resolved)
            if to_prefetch:
                seen: set[str] = set()
                deduped = [u for u in to_prefetch if not (u in seen or seen.add(u))]
                js_array = "[" + ",".join(f'"{u}"' for u in deduped) + "]"
                with suppress(Exception):
                    await page.evaluate(
                        f"Promise.all({js_array}.map(u => "
                        f"fetch(u, {{credentials: 'include'}}).then(r => r.arrayBuffer()).catch(()=>null)))"
                    )
                await asyncio.sleep(3.5)

        # Pick winner — m3u8 if we have one, else mp4.
        chosen_for_cookies: str | None = (
            captured_m3u8[0] if captured_m3u8 else (captured_mp4[0] if captured_mp4 else None)
        )

        # Collect cookies for the captured URL's domain.
        cookies_str = ""
        if chosen_for_cookies:
            with suppress(Exception):
                ctx = page.context
                cookie_list = await ctx.cookies([chosen_for_cookies])
                if cookie_list:
                    cookies_str = "; ".join(
                        f"{c['name']}={c['value']}" for c in cookie_list
                    )

    captured_m3u8 = _drop_ads(captured_m3u8, provider=provider, kind="m3u8")
    captured_mp4 = _drop_ads(captured_mp4, provider=provider, kind="mp4")

    if not captured_m3u8 and not captured_mp4:
        raise ExtractorError(
            f"{provider}: browser captured no .m3u8/.mp4 in {stream_wait_ms}ms"
            + (" (after CF challenge wait)" if cf_challenge_detected else "")
        )

    chosen = captured_m3u8[0] if captured_m3u8 else captured_mp4[0]
    kind = "hls" if ".m3u8" in chosen.lower() else "mp4"

    # Same single-use-token guard as the nodriver path above. No further
    # browser fallback exists after patchright, so raising here moves the
    # resolve loop on to the NEXT provider (filemoon/streamtape) instead of
    # handing the player an HLS URL whose every fetch will 502.
    if kind == "hls" and not captured_playlists:
        if captured_mp4:
            chosen = captured_mp4[0]
            kind = "mp4"
            log.info(
                "cuevana_browser_hls_bodyless_using_mp4",
                provider=provider,
                url=chosen[:140],
            )
        else:
            raise ExtractorError(
                f"{provider}: browser captured an HLS URL but no playlist "
                f"bodies; the token is single-use so a server-side refetch "
                f"would 403 — trying next provider"
            )

    actual_referer = captured_headers.get("referer", referer)
    actual_ua = captured_headers.get("user-agent", DEFAULT_UA)
    playlists_b64 = {
        u: base64.b64encode(b).decode("ascii")
        for u, b in captured_playlists.items()
    }
    log.info(
        "cuevana_browser_extract_ok",
        provider=provider,
        kind=kind,
        url=chosen[:140],
        cookie_count=cookies_str.count(";") + 1 if cookies_str else 0,
        playlist_count=len(playlists_b64),
        total_playlist_bytes=sum(len(b) for b in captured_playlists.values()),
        is_doolat=is_doolat,
        m3u8_count=len(captured_m3u8),
        mp4_count=len(captured_mp4),
    )
    return ExtractedStream(
        url=chosen,
        kind=kind,
        referer=actual_referer,
        user_agent=actual_ua,
        cookies=cookies_str,
        playlists_b64=playlists_b64,
        provider=provider,
    )
