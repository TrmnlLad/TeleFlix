#!/usr/bin/env python3
"""Reconnaissance: load a VidFast.pro page in real Chromium, capture every network
request, and surface anything that looks like a streamable media URL.

Run:
  uv run python scripts/recon_vidfast.py https://vidfast.pro/movie/27205

Output goes to stdout. Pipe to a file if you want to keep it.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import defaultdict
from urllib.parse import urlparse

from playwright.async_api import async_playwright, Request, Response, Route
from playwright_stealth import stealth_async


MEDIA_HINTS = (
    ".m3u8",
    ".mp4",
    ".mpd",
    ".ts",
    "/manifest",
    "/playlist",
    "/master",
)

INTERESTING_HOSTS = (
    "vidfast.pro",
    "vidfastpro",
    "trycloudflare",
    "googlevideo",
    "akamaihd",
    "fastly",
    "cloudfront",
    "anontongue",
    "streamtape",
)


async def recon(url: str) -> None:
    print(f"# Reconnaissance for {url}")
    print()
    requests_by_host: dict[str, list[dict]] = defaultdict(list)
    media_urls: list[dict] = []
    iframe_urls: list[str] = []
    console_messages: list[str] = []

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=False,  # Cloudflare blocks headless Chromium fingerprints. Run windowed.
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-features=IsolateOrigins,site-per-process",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            timezone_id="America/Los_Angeles",
        )
        page = await context.new_page()
        await stealth_async(page)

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

        def handle_frame(frame) -> None:  # type: ignore[no-untyped-def]
            iframe_urls.append(frame.url)

        page.on("request", handle_request)
        page.on("response", handle_response)
        page.on("frameattached", handle_frame)
        page.on(
            "console",
            lambda msg: console_messages.append(f"{msg.type}: {msg.text[:200]}"),
        )

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
        except Exception as e:
            print(f"## goto error\n{e}\n")

        # Give the player time to spin up.
        await asyncio.sleep(8)

        # Click any visible button. Print all clicks + wait between.
        for attempt in range(6):
            try:
                btn = await page.query_selector("button.MuiBox-root, button")
                if btn and await btn.is_visible():
                    box = await btn.bounding_box()
                    print(f"## attempt {attempt}: clicking button at {box}")
                    await btn.click(timeout=2_000, force=True)
                    await asyncio.sleep(3)
                else:
                    # Move mouse + click in player center as fallback
                    print(f"## attempt {attempt}: clicking video center")
                    await page.mouse.move(640, 400, steps=10)
                    await page.mouse.click(640, 400)
                    await asyncio.sleep(3)
            except Exception as e:
                print(f"## attempt {attempt} error: {e}")
                await asyncio.sleep(1)

        # Snapshot DOM for any inline iframes / video sources.
        try:
            iframe_html = await page.evaluate(
                """() => Array.from(document.querySelectorAll('iframe')).map(f => f.src)"""
            )
            video_html = await page.evaluate(
                """() => Array.from(document.querySelectorAll('video, source'))
                    .map(v => ({tag: v.tagName, src: v.src || v.currentSrc, type: v.type || ''}))"""
            )
        except Exception as e:
            print(f"## DOM snapshot error: {e}")
            iframe_html, video_html = [], []

        # Screenshot + DOM dump for debugging.
        try:
            await page.screenshot(path="/tmp/vf_screenshot.png", full_page=True)
            html_dump = await page.content()
            with open("/tmp/vf_post_load.html", "w") as f:
                f.write(html_dump)
            # Try to locate ANY clickable element near the video
            interactive = await page.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('button, [role=button], div[onclick], svg[role]').forEach(el => {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                            out.push({
                                tag: el.tagName,
                                role: el.getAttribute('role'),
                                aria: el.getAttribute('aria-label'),
                                cls: (el.className || '').toString().slice(0, 80),
                                text: (el.textContent || '').trim().slice(0, 60),
                                w: r.width, h: r.height,
                            });
                        }
                    });
                    return out.slice(0, 30);
                }"""
            )
            print()
            print("## clickable elements in page")
            for el in interactive:
                print(f"  {el}")
        except Exception as e:
            print(f"## debug snapshot error: {e}")

        await browser.close()

    print("## media-shaped requests/responses")
    if not media_urls:
        print("  (none captured)")
    for m in media_urls:
        print(json.dumps(m, indent=2))

    print()
    print("## iframes attached during page life")
    for u in dict.fromkeys(iframe_urls + (iframe_html or [])):
        if u and u != "about:blank":
            print(f"  {u}")
    if not iframe_urls and not iframe_html:
        print("  (none)")

    print()
    print("## <video>/<source> elements at end of recon")
    if video_html:
        print(json.dumps(video_html, indent=2))
    else:
        print("  (none)")

    print()
    print("## requests by host (top 12)")
    sorted_hosts = sorted(requests_by_host.items(), key=lambda kv: -len(kv[1]))[:12]
    for host, entries in sorted_hosts:
        print(f"  {host:<40} {len(entries):>4} requests")

    print()
    print("## interesting hosts (filtered)")
    for host, entries in requests_by_host.items():
        if any(hint in host.lower() for hint in INTERESTING_HOSTS) or "stream" in host.lower():
            for e in entries[:5]:
                print(f"  {host:<40} {e['method']:<5} {e['resource_type']:<12} {e['url'][:140]}")

    print()
    print("## ALL non-asset requests (xhr/fetch/media/document/other)")
    interesting_types = {"xhr", "fetch", "media", "document", "other", "websocket"}
    for host, entries in requests_by_host.items():
        for e in entries:
            if e["resource_type"] in interesting_types:
                print(f"  {e['method']:<5} {e['resource_type']:<10} {e['url'][:200]}")

    print()
    print("## console messages (first 20)")
    for m in console_messages[:20]:
        print(f"  {m}")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://vidfast.pro/movie/27205"
    asyncio.run(recon(target))
