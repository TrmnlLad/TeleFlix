#!/usr/bin/env python3
"""Patchright-based recon. Three changes vs the playwright version:

  1. Use `patchright` (Playwright fork with CDP-leak fixes) instead of vanilla playwright.
  2. Poll `document.querySelector('video').src` every second so we catch the stream URL
     even if our click loop misses the right button.
  3. Capture FULL request details (headers, response status) for the .cfd subdomain so we
     can see what the player's init handshake looks like.

Run:
  uv run python scripts/recon_patchright.py https://vidfast.pro/movie/27205
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from urllib.parse import urlparse

from patchright.async_api import async_playwright, Request, Response


MEDIA_HINTS = (".m3u8", ".mp4", ".mpd", ".ts", "/manifest", "/playlist", "/master")


async def recon(url: str) -> None:
    print(f"# recon (patchright) — {url}")
    print()
    requests_by_host: dict[str, list[dict]] = defaultdict(list)
    media_urls: list[dict] = []
    cfd_requests: list[dict] = []
    video_src_history: list[tuple[float, str]] = []

    async with async_playwright() as pw:
        # patchright recommends using a persistent context for max stealth.
        context = await pw.chromium.launch_persistent_context(
            user_data_dir="/tmp/vf-patchright-profile",
            channel="chrome",  # use real Chrome if installed, else falls back to Chromium
            headless=False,
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else await context.new_page()

        async def handle_request(req: Request) -> None:
            host = urlparse(req.url).hostname or "?"
            entry = {
                "method": req.method,
                "url": req.url,
                "resource_type": req.resource_type,
            }
            requests_by_host[host].append(entry)
            url_lower = req.url.lower()
            if any(h in url_lower for h in MEDIA_HINTS):
                media_urls.append({"host": host, **entry})
            if ".cfd" in host:
                cfd_requests.append({"host": host, **entry, "headers": dict(req.headers)})

        async def handle_response(resp: Response) -> None:
            ct = resp.headers.get("content-type", "")
            if (
                "mpegurl" in ct
                or "video/" in ct
                or any(h in resp.url.lower() for h in MEDIA_HINTS)
            ):
                media_urls.append(
                    {
                        "host": urlparse(resp.url).hostname,
                        "url": resp.url,
                        "status": resp.status,
                        "content_type": ct,
                        "from": "response",
                    }
                )
            if ".cfd" in (urlparse(resp.url).hostname or ""):
                try:
                    body_preview = (await resp.body())[:500]
                except Exception:
                    body_preview = b""
                cfd_requests.append(
                    {
                        "from": "response",
                        "url": resp.url,
                        "status": resp.status,
                        "content_type": ct,
                        "body_preview": body_preview.decode("utf-8", errors="replace")[:500],
                    }
                )

        page.on("request", handle_request)
        page.on("response", handle_response)
        page.on(
            "console",
            lambda msg: print(f"[console:{msg.type}] {msg.text[:160]}")
            if msg.type in ("error", "warning")
            else None,
        )

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            print("## page loaded")
        except Exception as e:
            print(f"## goto error: {e}")
            await context.close()
            return

        # Pump simulated user activity for ~30s and watch the video src.
        start = asyncio.get_event_loop().time()
        click_count = 0
        while asyncio.get_event_loop().time() - start < 30:
            elapsed = asyncio.get_event_loop().time() - start

            # Capture current video.src
            try:
                src = await page.evaluate(
                    """() => {
                        const v = document.querySelector('video');
                        return v ? (v.src || v.currentSrc || '') : '';
                    }"""
                )
                if src and (not video_src_history or video_src_history[-1][1] != src):
                    print(f"[t={elapsed:.1f}s] video.src = {src[:200]}")
                    video_src_history.append((elapsed, src))
            except Exception:
                pass

            # Click the play button periodically
            if click_count < 6:
                try:
                    btn = await page.query_selector("button.MuiBox-root, button")
                    if btn and await btn.is_visible():
                        await btn.click(timeout=1500, force=True)
                        click_count += 1
                        print(f"[t={elapsed:.1f}s] clicked button (#{click_count})")
                except Exception:
                    pass

            await asyncio.sleep(1)

        # Final screenshot
        try:
            await page.screenshot(path="/tmp/vf_patchright.png", full_page=True)
            print("## screenshot saved → /tmp/vf_patchright.png")
        except Exception:
            pass

        await context.close()

    print()
    print("## final video src history")
    for t, s in video_src_history:
        print(f"  t={t:.1f}s  {s[:200]}")
    if not video_src_history:
        print("  (video.src remained empty throughout)")

    print()
    print("## media-shaped requests")
    for m in media_urls:
        print(f"  {json.dumps(m)[:300]}")
    if not media_urls:
        print("  (none)")

    print()
    print("## .cfd subdomain activity")
    for r in cfd_requests[:10]:
        print(f"  {json.dumps(r)[:400]}")
    if not cfd_requests:
        print("  (none)")

    print()
    print("## requests by host")
    for host, entries in sorted(requests_by_host.items(), key=lambda kv: -len(kv[1]))[:10]:
        print(f"  {host:<55} {len(entries):>4}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://vidfast.pro/movie/27205"
    asyncio.run(recon(target))
