"""VidFast stream extractor — invisible, single-stream capture.

One `extract()` call opens VidFast in an OFF-SCREEN patchright window, triggers
play programmatically (no visible clicking), and captures the default server's
m3u8 off the network. It does NOT walk the server "cloud"-icon picker to collect
extra servers: that clicking spawned ad popups and thrashed the player. One
reliable stream beats seven flaky ones. If (and only if) the default server
stays silent, it falls back to trying the picker via JS dispatch, first-hit-wins.

Why a browser at all: VidFast's source URL is minted by heavily obfuscated
client-side AES — pure-HTTP replication isn't practical and breaks on every
cipher rotation. Letting the site's own JS run and sniffing the resulting m3u8
is the robust path.

The result is a list of `ServerStream` objects with proxy URLs the frontend can
play via hls.js.

Built on reconnaissance (`scripts/deep_recon.py`):
  - patchright + persistent context (windowed) bypasses Cloudflare; headless does
    NOT. We render the window off-screen so "windowed" is invisible in practice.
  - VidFast's CDN 403s browser-originated fetches unless the Referer matches the
    player origin — which moved vidfast.pro → vidfast.vc. We therefore CAPTURE the
    real Referer/UA the player used rather than hardcoding it.
  - Server URLs come in two schemes: `/cdn{N}/{token}/...` and `/afc7d47f/{long}/...`.

Serving path: each captured stream is registered with the hardened cuevana stream
proxy (`remember_cuevana_stream` → `/cuevana/stream/{id}/...`), not the legacy
`/stream/` proxy. That proxy fetches upstream with curl_cffi's real Chrome TLS/H2
fingerprint, forwards the captured Referer/UA/cookies, strips the junk byte-prefix
VidFast disguises .ts segments with, and falls back to the CF Worker on
datacenter-IP blocks — the exact hardening the old plain-httpx proxy lacked, and
the difference between "plays" and "stuck on loading stream". VidFast's master +
variant tokens are reusable and CDN-cached ~4h, so the proxy live-refetches every
playlist (no single-use-token pre-caching needed, unlike cuevana).
"""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.api.cuevana_stream_proxy import remember_cuevana_stream
from app.config import get_settings
from app.errors import ExtractionFailed
from app.extractors import browser_pool
from app.extractors.cuevana.base import DEFAULT_UA
from app.logging_config import get_logger
from app.resolvers import vidfast as vidfast_url

log = get_logger(__name__)

ContentType = Literal["movie", "series"]

# Capture ANY .m3u8 the player fetches. VidFast's master is `playlist.m3u8`
# and fires first, so the first captured URL is the top playlist — matching the
# extension (not the exact name) is robust to VidFast renaming it.
M3U8_MARKER = ".m3u8"
URL_PATH_PATTERN = re.compile(r"^/([^/]+)/([^/]+)/")

# Fallback picker order, tried ONLY when the default server is silent — one at a
# time, stopping at the first that emits. We deliberately no longer walk the
# whole list to collect extra servers: that clicking is what spawned ad popups
# and thrashed the player. One reliable stream is the goal.
FALLBACK_SERVERS: tuple[str, ...] = ("vFast", "Max", "vRapid", "Oscar", "Alpha", "Charlie")

# Play trigger: nudge the player up to MAX_PLAY_ATTEMPTS times, polling
# PLAY_POLL_S between nudges (~20s total) for the default server's m3u8.
MAX_PLAY_ATTEMPTS = 8
PLAY_POLL_S = 2.5
# Per-server wait while iterating the picker on a silent default.
FALLBACK_ITER_WAIT_S = 6.0
INTER_CLICK_REST_S = 1.0

# Programmatic play trigger. Runs entirely in-page (no OS mouse), aimed at the
# CENTER of the viewport — the big play button — so it never lands on the small
# server/quality icons in the corner panel (the ones whose clicking spawned the
# ad-popup thrash). Mutes + calls video.play() and dispatches a full pointer
# gesture on whatever element sits dead-center.
_PLAY_NUDGE_JS = """() => {
  const v = document.querySelector('video');
  if (v) {
    try { v.muted = true; const p = v.play && v.play(); if (p && p.catch) p.catch(() => {}); }
    catch (e) {}
  }
  const cx = Math.floor(window.innerWidth / 2), cy = Math.floor(window.innerHeight / 2);
  const el = document.elementFromPoint(cx, cy);
  if (el) {
    const o = { bubbles: true, cancelable: true, view: window, clientX: cx, clientY: cy };
    el.dispatchEvent(new PointerEvent('pointerdown', o));
    el.dispatchEvent(new MouseEvent('mousedown', o));
    el.dispatchEvent(new PointerEvent('pointerup', o));
    el.dispatchEvent(new MouseEvent('mouseup', o));
    el.dispatchEvent(new MouseEvent('click', o));
  }
  return !!v;
}"""

# Friendly UI labels for the picker.
LABEL_MAP = {
    "vEdge": "Standard",
    "vFast": "4K",
    "Max": "Alternative",
    "vRapid": "Backup 1",
    "Oscar": "Backup 2",
    "Alpha": "Backup 3",
    "Charlie": "Backup 4",
}


class ServerStream(BaseModel):
    name: str = Field(..., description="VidFast's internal server name (e.g. 'vEdge').")
    label: str = Field(..., description="Human-friendly label for the picker.")
    m3u8_url: str = Field(..., description="Proxy URL — feed this to hls.js.")
    is_default: bool = Field(default=False)
    is_4k: bool = Field(default=False)
    audio: str = Field(default="")


class ExtractionResult(BaseModel):
    servers: list[ServerStream]
    extracted_at: str
    ttl_seconds: int


async def extract(
    *,
    tmdb_id: int,
    type: ContentType,
    season: int | None = None,
    episode: int | None = None,
) -> ExtractionResult:
    """Open VidFast off-screen, trigger play, capture the default stream."""
    settings = get_settings()
    if not settings.extraction_enabled:
        raise ExtractionFailed(
            "Stream extraction is disabled.",
            details={"hint": "Set EXTRACTION_ENABLED=true."},
        )

    page_url = vidfast_url.build_url(
        tmdb_id=tmdb_id,
        type=type,
        season=season,
        episode=episode,
    )

    log.info("extract_start", page_url=page_url)

    async with browser_pool.lease_context() as context:
        captured, auth = await _extract_in_one_tab(
            context, page_url, settings.extraction_timeout_s
        )

    streams = await _build_streams(captured, auth)
    if not streams:
        raise ExtractionFailed(
            "No streams could be extracted from VidFast.",
            details={"page_url": page_url},
        )

    log.info(
        "extract_complete",
        page_url=page_url,
        servers=[s.name for s in streams],
    )
    return ExtractionResult(
        servers=streams,
        extracted_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        ttl_seconds=settings.cache_ttl_m3u8_s,
    )


# -------- internals --------


async def _extract_in_one_tab(
    context: Any, page_url: str, timeout_s: float
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Invisible, single-tab, single-stream extraction.

    Phase 1 — trigger play PROGRAMMATICALLY (JS video.play() + a center-of-player
              pointer gesture + Space/k), capturing the default server's m3u8.
    Phase 2 — only if the default stays silent, iterate the picker via JS
              dispatch, stopping at the FIRST server that emits.

    No collect-all server walk: that clicking spawned ad popups and thrashed the
    player. Returns `(captured_servers, auth)` where `auth` carries the real
    Referer/UA/cookies the player used, for the proxy to replay upstream.
    """
    page = await context.new_page()
    queue: asyncio.Queue[str] = asyncio.Queue()
    captured_headers: dict[str, str] = {}

    def _snapshot_headers(req: Any) -> None:
        # Snapshot the auth context of the FIRST playlist request only —
        # every subsequent segment/variant fetch inherits the same Referer.
        # This is what makes the fix survive VidFast's domain hops: instead
        # of hardcoding a Referer that goes stale on the next pro→vc-style
        # move, we replay whatever the player actually sent.
        if captured_headers:
            return
        with suppress(Exception):
            headers = req.headers
            for h in ("referer", "user-agent", "origin"):
                v = headers.get(h)
                if v:
                    captured_headers[h] = v

    def on_request(req: Any) -> None:
        # Match the .m3u8 extension on the path (ignore any query string).
        if M3U8_MARKER in req.url.lower().split("?", 1)[0]:
            _snapshot_headers(req)
            with suppress(asyncio.QueueFull):
                queue.put_nowait(req.url)

    page.on("request", on_request)

    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=int(timeout_s * 1000))

        # Phase 1: programmatic play on the default server.
        stream_url = await _trigger_play_and_capture(page, queue)

        # Phase 2: silent default → iterate the picker, first hit wins.
        default_name = "vEdge"
        if stream_url is None:
            available = await _read_server_list(page)
            default_name = next(
                (s["name"] for s in available if s["is_default"]), "vEdge"
            )
            log.info(
                "extract_default_silent_iterating_picker",
                page_default=default_name,
                available_count=len(available),
            )
            stream_url, hit_name = await _iterate_picker_until_stream(
                page, queue, available, default_name
            )
            if hit_name:
                default_name = hit_name
        else:
            # Best-effort: name the captured default for a nicer picker label.
            with suppress(Exception):
                available = await _read_server_list(page)
                default_name = next(
                    (s["name"] for s in available if s["is_default"]), default_name
                )

        if stream_url is None:
            raise ExtractionFailed(
                "VidFast player emitted no m3u8 (default + picker fallback).",
                details={"page_url": page_url},
            )

        captured: dict[str, dict[str, Any]] = {
            default_name: {
                "url": stream_url,
                "audio": "",
                "is_default": True,
                "is_4k": "vfast" in default_name.lower(),
            }
        }

        # Cookies for the captured stream's domain. VidFast's rotating *.cfd
        # gate JS may set a session cookie the CDN validates before serving
        # the m3u8; forwarding it through the proxy keeps segment fetches
        # authorized. Best-effort — absence just means the CDN gates on
        # Referer alone (the common case).
        cookies_str = ""
        with suppress(Exception):
            cookie_list = await page.context.cookies([stream_url])
            if cookie_list:
                cookies_str = "; ".join(
                    f"{c['name']}={c['value']}" for c in cookie_list
                )

        fallback_referer = f"{get_settings().vidfast_base_url.rstrip('/')}/"
        auth = {
            "referer": captured_headers.get("referer", fallback_referer),
            "user_agent": captured_headers.get("user-agent", DEFAULT_UA),
            "cookies": cookies_str,
        }
        return captured, auth
    finally:
        with suppress(Exception):
            await page.close()


async def _trigger_play_and_capture(
    page: Any, queue: asyncio.Queue[str]
) -> str | None:
    """Nudge the player into requesting its m3u8, entirely via JS + keyboard.

    Returns the first captured .m3u8 URL, or None if the default server never
    emitted within the budget (caller then tries the picker).
    """
    for attempt in range(MAX_PLAY_ATTEMPTS):
        if not queue.empty():
            return await queue.get()
        with suppress(Exception):
            await page.evaluate(_PLAY_NUDGE_JS)
        # Keyboard play toggles as a belt-and-suspenders nudge — harmless if the
        # JS gesture already started playback.
        with suppress(Exception):
            await page.keyboard.press("Space")
        with suppress(Exception):
            await page.keyboard.press("k")
        try:
            return await asyncio.wait_for(queue.get(), timeout=PLAY_POLL_S)
        except TimeoutError:
            log.debug("extract_play_nudge_silent", attempt=attempt)
            continue
    return None


async def _iterate_picker_until_stream(
    page: Any,
    queue: asyncio.Queue[str],
    available: list[dict[str, Any]],
    default_name: str,
) -> tuple[str | None, str | None]:
    """Try each server in the picker (curated order first) via JS dispatch,
    stopping at the FIRST that emits an m3u8. Returns (url, server_name)."""
    names = {s["name"] for s in available}
    order = [n for n in FALLBACK_SERVERS if n in names and n != default_name] + [
        s["name"]
        for s in available
        if s["name"] not in FALLBACK_SERVERS and s["name"] != default_name
    ]
    for candidate in order:
        while not queue.empty():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        if not await _click_server_row(page, candidate):
            continue
        try:
            url = await asyncio.wait_for(queue.get(), timeout=FALLBACK_ITER_WAIT_S)
            log.info("extract_picker_fallback_succeeded", server=candidate)
            return url, candidate
        except TimeoutError:
            await asyncio.sleep(INTER_CLICK_REST_S)
            continue
    return None, None


async def _read_server_list(page: Any) -> list[dict[str, Any]]:
    """Read every server row from the DOM. Hash-class-agnostic — finds rows by
    structural pattern (a leaf div containing 'Original audio')."""
    raw = await page.evaluate(
        """() => {
            const out = [];
            const seen = new Set();
            const audioLeaves = Array.from(document.querySelectorAll('div')).filter(d =>
                d.children.length === 0 &&
                /^Original audio/i.test((d.textContent || '').trim())
            );
            for (const audioEl of audioLeaves) {
                const audioText = (audioEl.textContent || '').trim();
                const container = audioEl.parentElement;
                if (!container) continue;
                const sib = Array.from(container.children).find(c =>
                    c !== audioEl &&
                    c.children.length === 0 &&
                    (c.textContent || '').trim().length > 0
                );
                if (!sib) continue;
                const name = (sib.textContent || '').trim();
                if (!/^[A-Za-z][A-Za-z0-9 ]{0,28}$/.test(name)) continue;
                if (seen.has(name)) continue;
                seen.add(name);
                out.push({ name, audio: audioText });
            }
            return out;
        }"""
    )
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for i, entry in enumerate(raw):
        name = (entry.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        audio = (entry.get("audio") or "").strip()
        rows.append(
            {
                "name": name,
                "audio": audio,
                "is_default": i == 0,
                "is_4k": "4k" in audio.lower(),
            }
        )
    return rows


async def _click_server_row(page: Any, server_name: str) -> bool:
    """Find the row matching `server_name`, scroll it into view, dispatch click events.

    Uses content-pattern matching (not MUI hash classes — those rotate per deploy).
    """
    return bool(
        await page.evaluate(
            """(target) => {
                const fire = (el) => {
                    const opts = { bubbles: true, cancelable: true, view: window };
                    el.dispatchEvent(new PointerEvent('pointerdown', opts));
                    el.dispatchEvent(new MouseEvent('mousedown', opts));
                    el.dispatchEvent(new PointerEvent('pointerup', opts));
                    el.dispatchEvent(new MouseEvent('mouseup', opts));
                    el.dispatchEvent(new MouseEvent('click', opts));
                };
                const audioLeaves = Array.from(document.querySelectorAll('div')).filter(d =>
                    d.children.length === 0 &&
                    /^Original audio/i.test((d.textContent || '').trim())
                );
                for (const audioEl of audioLeaves) {
                    const container = audioEl.parentElement;
                    if (!container) continue;
                    const nameEl = Array.from(container.children).find(c =>
                        c !== audioEl &&
                        c.children.length === 0 &&
                        (c.textContent || '').trim() === target
                    );
                    if (!nameEl) continue;
                    const row = container.parentElement || container;
                    row.scrollIntoView({ block: 'center', inline: 'center' });
                    fire(row); fire(container); fire(nameEl);
                    return true;
                }
                return false;
            }""",
            server_name,
        )
    )


def _signature_of(m3u8_url: str) -> str:
    """A real server-switch changes (host, prefix, token). Comparing the triple
    detects switches regardless of which URL scheme the server uses."""
    parsed = urlparse(m3u8_url)
    m = URL_PATH_PATTERN.search(parsed.path)
    if not m:
        return f"{parsed.netloc}|?|?"
    return f"{parsed.hostname or '?'}|{m.group(1)}|{m.group(2)}"


async def _build_streams(
    captured: dict[str, dict[str, Any]],
    auth: dict[str, str],
) -> list[ServerStream]:
    """Dedupe by upstream signature, register each distinct stream with the
    hardened cuevana stream proxy, return sorted `ServerStream` objects
    (default first, then 4K, then everything else).
    """
    by_signature: dict[str, ServerStream] = {}
    for name, info in captured.items():
        url = info["url"]
        sig = _signature_of(url)
        if sig in by_signature:
            continue

        if not urlparse(url).hostname:
            log.warning("extract_unparseable_url", server=name, url=url)
            continue

        # playlists_b64={} on purpose. VidFast master/variant tokens are
        # reusable and CDN-cached (~4h), so the proxy can live-refetch every
        # playlist with the captured Referer — no single-use-token pre-cache
        # needed. An empty map also keeps the proxy's variant-drop filter
        # OFF, so the full ABR ladder (1080/720/480) survives the rewrite.
        stream_id = await remember_cuevana_stream(
            upstream_url=url,
            referer=auth["referer"],
            user_agent=auth["user_agent"],
            cookies=auth.get("cookies", ""),
            playlists_b64={},
        )
        proxy_url = f"/cuevana/stream/{stream_id}/playlist.m3u8"

        by_signature[sig] = ServerStream(
            name=name,
            label=LABEL_MAP.get(name, name),
            m3u8_url=proxy_url,
            is_default=info.get("is_default", False),
            is_4k=info.get("is_4k", False),
            audio=info.get("audio", "") or "",
        )

    def sort_key(s: ServerStream) -> tuple[int, int]:
        if s.is_default:
            return (0, 0)
        if s.is_4k:
            return (1, 0)
        if s.name in FALLBACK_SERVERS:
            return (2, FALLBACK_SERVERS.index(s.name))
        return (3, 0)

    return sorted(by_signature.values(), key=sort_key)
