#!/usr/bin/env python3
"""Open a VidFast page in patchright, click play, wait for the full player UI to settle,
then dump every interactive element + every fetch URL pattern. Goal: figure out what the
'server picker' looks like in VidFast's player so we can iterate through each option and
capture the m3u8 it produces.

Run:
  uv run python scripts/recon_servers.py https://vidfast.pro/movie/27205
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import defaultdict

from patchright.async_api import async_playwright


async def recon(url: str) -> None:
    print(f"# server-picker recon — {url}")
    print()

    media_urls: set[str] = set()
    api_calls: list[dict] = []

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir="/tmp/vf-patchright-profile",
            channel="chrome",
            headless=False,
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else await context.new_page()

        def on_request(req):
            url_l = req.url.lower()
            if any(h in url_l for h in [".m3u8", ".mp4", ".mpd"]):
                media_urls.add(req.url)
            if any(seg in url_l for seg in ["/api/", "/sources", "/source", "/players", "/embeds", "/embed", "/servers"]):
                api_calls.append({"method": req.method, "url": req.url})

        page.on("request", on_request)

        await page.goto(url, wait_until="domcontentloaded", timeout=20_000)

        # Click play to bring up the full player chrome.
        for _ in range(5):
            try:
                btn = await page.wait_for_selector("button.MuiBox-root", timeout=3_000)
                if btn:
                    await btn.click(force=True, timeout=2_000)
                    break
            except Exception:
                pass
            await asyncio.sleep(1.5)

        # Give the player time to render the full UI (settings, server menu, etc).
        await asyncio.sleep(8)

        # Hover the video so the controls show.
        try:
            video = await page.query_selector("video")
            if video:
                box = await video.bounding_box()
                if box:
                    await page.mouse.move(box["x"] + 100, box["y"] + 100, steps=10)
        except Exception:
            pass

        await asyncio.sleep(2)

        # Now dump every interactive element with visible text.
        elements = await page.evaluate(
            """() => {
                const results = [];
                const walk = (node) => {
                    if (!(node instanceof Element)) return;
                    const r = node.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) return;
                    const tag = node.tagName.toLowerCase();
                    const interactive =
                        tag === 'button' ||
                        tag === 'a' ||
                        node.hasAttribute('onclick') ||
                        node.getAttribute('role') === 'button' ||
                        node.getAttribute('role') === 'menuitem' ||
                        node.getAttribute('role') === 'tab';
                    if (interactive) {
                        results.push({
                            tag,
                            role: node.getAttribute('role'),
                            aria: node.getAttribute('aria-label'),
                            text: (node.textContent || '').trim().slice(0, 100),
                            cls: (node.className || '').toString().slice(0, 100),
                        });
                    }
                    for (const c of node.children) walk(c);
                };
                walk(document.body);
                return results;
            }"""
        )

        # Drill into the server-picker button's child structure.
        server_dom = await page.evaluate(
            """() => {
                const buttons = Array.from(document.querySelectorAll('button'));
                const target = buttons.find(b =>
                    /vEdge|vRapid|Max|Alpha|vFast/i.test(b.textContent || '')
                );
                if (!target) return null;
                const dump = (el, depth = 0) => {
                    const r = el.getBoundingClientRect();
                    const me = {
                        depth,
                        tag: el.tagName.toLowerCase(),
                        cls: (el.className || '').toString().slice(0, 80),
                        text: (el.textContent || '').trim().slice(0, 60),
                        w: Math.round(r.width),
                        h: Math.round(r.height),
                        children: [],
                    };
                    if (depth < 6) {
                        for (const c of el.children) {
                            me.children.push(dump(c, depth + 1));
                        }
                    }
                    return me;
                };
                return dump(target);
            }"""
        )
        print()
        print("## server-picker button DOM (first 6 levels)")
        if server_dom:
            def render(node, indent=0):
                pad = "  " * indent
                print(f"{pad}<{node['tag']}> {node['w']}x{node['h']} text='{node['text'][:50]}' cls='{node['cls'][:50]}'")
                for c in node.get("children", []):
                    render(c, indent + 1)
            render(server_dom)
        else:
            print("  (button not found)")

        # Also try to find any server-list-shaped DOM nodes by text content.
        server_candidates = await page.evaluate(
            """() => {
                const out = [];
                const re = /server\\s*\\d+|flix|vidsrc|vidlink|vidcloud|embed|upcloud|filemoon|streamtape|streamwish|doodstream|mixdrop/i;
                document.querySelectorAll('*').forEach(el => {
                    const text = (el.textContent || '').trim();
                    if (text && text.length < 200 && re.test(text)) {
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                            out.push({
                                tag: el.tagName.toLowerCase(),
                                cls: (el.className || '').toString().slice(0, 100),
                                text: text.slice(0, 120),
                            });
                        }
                    }
                });
                return out.slice(0, 40);
            }"""
        )

        await page.screenshot(path="/tmp/vf_servers.png", full_page=True)
        await context.close()

    print("## media URLs captured")
    for u in media_urls:
        print(f"  {u}")
    if not media_urls:
        print("  (none)")

    print()
    print("## API-shaped calls (might tell us the server endpoint)")
    for c in api_calls[:30]:
        print(f"  {c['method']} {c['url'][:200]}")
    if not api_calls:
        print("  (none)")

    print()
    print(f"## interactive elements ({len(elements)})")
    for e in elements[:60]:
        line = f"  <{e['tag']}>"
        if e["aria"]:
            line += f" aria='{e['aria']}'"
        if e["role"]:
            line += f" role='{e['role']}'"
        if e["text"]:
            line += f" text='{e['text']}'"
        if e["cls"]:
            line += f" cls='{e['cls'][:60]}'"
        print(line)

    print()
    print("## server-name candidates (regex match)")
    for s in server_candidates:
        print(f"  <{s['tag']}> '{s['text'][:80]}'  cls='{s['cls'][:60]}'")
    if not server_candidates:
        print("  (no matches — server names may be inside Shadow DOM or fetched lazily)")


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://vidfast.pro/movie/27205"
    asyncio.run(recon(target))
