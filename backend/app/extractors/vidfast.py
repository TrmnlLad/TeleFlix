"""VidFast stream extractor — single-tab sequential.

One `extract()` call opens patchright, clicks play, captures the default server's
m3u8, then clicks each TARGET_SERVERS entry and captures any distinct streams.
Aliases get filtered by upstream signature.

The result is a list of `ServerStream` objects with proxy URLs the frontend can
play via hls.js. Server switching in the player is client-side — backend has no
per-server endpoint.

Built on reconnaissance (`scripts/deep_recon.py`):
  - patchright + persistent context (windowed) bypasses Cloudflare. Headless does NOT.
  - VidFast's CDN blocks browser-originated requests; proxy adds `Referer: https://vidfast.pro/`.
  - Server URLs come in two schemes: `/cdn{N}/{token}/...` and `/afc7d47f/{long}/...`.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.api import stream_proxy
from app.config import get_settings
from app.errors import ExtractionFailed
from app.extractors import browser_pool
from app.logging_config import get_logger
from app.resolvers import vidfast as vidfast_url

log = get_logger(__name__)

ContentType = Literal["movie", "series"]

PLAYLIST_MARKER = "playlist.m3u8"
URL_PATH_PATTERN = re.compile(r"^/([^/]+)/([^/]+)/")

# Servers we proactively click after capturing default. Distinct-upstream candidates
# first; aliases get filtered by signature dedup.
TARGET_SERVERS: tuple[str, ...] = ("vFast", "Max", "Oscar", "vRapid", "Alpha", "Charlie")

# Wait windows. Total extraction must stay under CF tunnel's ~100s timeout.
POST_PLAY_WAIT_S = 8.0
POST_SWITCH_WAIT_S = 8.0
FALLBACK_ITER_WAIT_S = 5.0
INTER_CLICK_REST_S = 1.0
MAX_PLAY_CLICKS = 6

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
    """Open VidFast, walk the curated server list, return all distinct streams."""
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

    log.info("extract_start", page_url=page_url, targets=len(TARGET_SERVERS) + 1)

    async with browser_pool.lease_context() as context:
        captured = await _extract_in_one_tab(
            context, page_url, settings.extraction_timeout_s
        )

    streams = await _build_streams(captured)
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
) -> dict[str, dict[str, Any]]:
    """Sequential single-tab extraction with fallback iteration.

    Phase 1 — click big play button. Capture default server's m3u8.
    Phase 2 — if play was silent (vEdge dead), iterate every server in the panel
              until one emits. That becomes the "default".
    Phase 3 — click each TARGET_SERVERS entry; capture any with a distinct upstream
              signature.
    """
    page = await context.new_page()
    queue: asyncio.Queue[str] = asyncio.Queue()

    def on_request(req: Any) -> None:
        if PLAYLIST_MARKER in req.url:
            with suppress(asyncio.QueueFull):
                queue.put_nowait(req.url)

    page.on("request", on_request)

    try:
        await page.goto(page_url, wait_until="domcontentloaded", timeout=int(timeout_s * 1000))

        # Phase 1: play button.
        default_url: str | None = None
        with suppress(ExtractionFailed):
            default_url = await _click_play_and_capture(page, queue)

        # Settle + reveal panel.
        with suppress(Exception):
            video = await page.query_selector("video")
            if video:
                box = await video.bounding_box()
                if box:
                    await page.mouse.move(box["x"] + 100, box["y"] + 100, steps=10)
        await asyncio.sleep(POST_PLAY_WAIT_S)

        available = await _read_server_list(page)
        page_default_name = next(
            (s["name"] for s in available if s["is_default"]),
            "vEdge",
        )

        # Phase 2: iterate panel if play was silent.
        if default_url is None:
            log.info(
                "extract_default_play_silent_iterating",
                page_default=page_default_name,
                available_count=len(available),
            )
            search_order = [
                name
                for name in TARGET_SERVERS
                if name in {s["name"] for s in available} and name != page_default_name
            ] + [
                s["name"]
                for s in available
                if s["name"] not in TARGET_SERVERS and s["name"] != page_default_name
            ]
            for candidate in search_order:
                while not queue.empty():
                    with suppress(asyncio.QueueEmpty):
                        queue.get_nowait()
                clicked = await _click_server_row(page, candidate)
                if not clicked:
                    continue
                try:
                    default_url = await asyncio.wait_for(
                        queue.get(), timeout=FALLBACK_ITER_WAIT_S
                    )
                    page_default_name = candidate
                    log.info("extract_fallback_succeeded", server=candidate)
                    break
                except TimeoutError:
                    await asyncio.sleep(INTER_CLICK_REST_S)
                    continue

        if default_url is None:
            raise ExtractionFailed(
                "No server in VidFast's picker emitted an m3u8.",
                details={"page_default": page_default_name, "tried": len(available)},
            )

        captured: dict[str, dict[str, Any]] = {
            page_default_name: {
                "url": default_url,
                "audio": next(
                    (s["audio"] for s in available if s["name"] == page_default_name),
                    "",
                ),
                "is_default": True,
                "is_4k": "vfast" in page_default_name.lower(),
            }
        }
        default_signature = _signature_of(default_url)
        available_names = {s["name"] for s in available}

        # Phase 3: try the rest of the curated targets.
        for target in TARGET_SERVERS:
            if target == page_default_name or target in captured:
                continue
            if target not in available_names:
                continue

            while not queue.empty():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()

            clicked = await _click_server_row(page, target)
            if not clicked:
                continue

            new_url = await _wait_for_new_signature(
                queue, default_signature, POST_SWITCH_WAIT_S
            )
            if not new_url:
                await asyncio.sleep(INTER_CLICK_REST_S)
                continue

            info = next((s for s in available if s["name"] == target), {})
            captured[target] = {
                "url": new_url,
                "audio": info.get("audio", ""),
                "is_default": False,
                "is_4k": "4k" in (info.get("audio", "") or "").lower(),
            }
            await asyncio.sleep(INTER_CLICK_REST_S)

        return captured
    finally:
        with suppress(Exception):
            await page.close()


async def _click_play_and_capture(page: Any, queue: asyncio.Queue[str]) -> str:
    """Click the big play button until an m3u8 fires."""
    for attempt in range(MAX_PLAY_CLICKS):
        if not queue.empty():
            return await queue.get()
        try:
            btn = await page.wait_for_selector("button.MuiBox-root", timeout=2_500)
            if btn:
                await btn.click(force=True, timeout=2_000)
        except Exception as e:
            log.debug("extract_play_click_failed", attempt=attempt, error=str(e))
        try:
            return await asyncio.wait_for(queue.get(), timeout=3.0)
        except TimeoutError:
            continue

    raise ExtractionFailed(
        "VidFast player did not emit a playlist.m3u8 after the play-button budget.",
        details={"attempts": MAX_PLAY_CLICKS},
    )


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


async def _wait_for_new_signature(
    queue: asyncio.Queue[str], baseline_signature: str, total_timeout_s: float
) -> str | None:
    """Drain queue until an m3u8 with a non-baseline signature appears, or timeout."""
    deadline = asyncio.get_event_loop().time() + total_timeout_s
    while True:
        remaining = deadline - asyncio.get_event_loop().time()
        if remaining <= 0:
            return None
        try:
            candidate = await asyncio.wait_for(queue.get(), timeout=remaining)
        except TimeoutError:
            return None
        if _signature_of(candidate) != baseline_signature:
            return candidate


async def _build_streams(
    captured: dict[str, dict[str, Any]],
) -> list[ServerStream]:
    """Dedupe by signature, register stream IDs in the proxy cache, return sorted
    `ServerStream` objects (default first, then 4K, then everything else)."""
    by_signature: dict[str, ServerStream] = {}
    for name, info in captured.items():
        url = info["url"]
        sig = _signature_of(url)
        if sig in by_signature:
            continue

        parsed = urlparse(url)
        m = URL_PATH_PATTERN.match(parsed.path)
        if not m or not parsed.hostname:
            log.warning("extract_unparseable_url", server=name, url=url)
            continue
        prefix = m.group(1)
        token = m.group(2)

        stream_id = uuid.uuid4().hex[:16]
        await stream_proxy.remember_stream(
            stream_id=stream_id,
            host=parsed.hostname,
            prefix=prefix,
            token=token,
        )
        proxy_url = f"/stream/{stream_id}/playlist.m3u8"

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
        if s.name in TARGET_SERVERS:
            return (2, TARGET_SERVERS.index(s.name))
        return (3, 0)

    return sorted(by_signature.values(), key=sort_key)
