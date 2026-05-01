#!/usr/bin/env python3
"""ONE expensive recon pass that answers: what actually changes when you click each
VidFast server? Captures full network detail, JS state, and video.src across clicks.

Run once and read /tmp/vf_deep_recon.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from urllib.parse import urlparse

from patchright.async_api import async_playwright


SERVERS = ["vEdge", "vRapid", "Max", "Alpha", "vFast", "Charlie", "Oscar"]


async def run(url: str) -> None:
    findings: dict = {
        "url": url,
        "initial_window_state": None,
        "initial_html_url_hits": [],
        "per_server": [],
    }

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir="/tmp/vf-patchright-profile",
            channel="chrome",
            headless=False,
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else await context.new_page()

        all_requests: list[dict] = []
        all_responses: dict[str, dict] = {}

        page.on(
            "request",
            lambda req: all_requests.append(
                {
                    "method": req.method,
                    "url": req.url,
                    "type": req.resource_type,
                    "host": urlparse(req.url).hostname,
                }
            ),
        )

        os.makedirs("/tmp/vf_js", exist_ok=True)
        for f in os.listdir("/tmp/vf_js"):
            try:
                os.unlink(f"/tmp/vf_js/{f}")
            except Exception:
                pass

        js_counter = {"n": 0}

        async def cap_response(resp):
            try:
                ct = resp.headers.get("content-type", "")
                host = urlparse(resp.url).hostname or ""

                # Save full JS from .cfd / vidfast.pro / 10017.workers.dev so we can read it.
                if "javascript" in ct and any(
                    h in host for h in [".cfd", "vidfast.pro", "10017.workers.dev"]
                ):
                    js_counter["n"] += 1
                    body = await resp.body()
                    safe_name = f"{js_counter['n']:03d}__{host}__{urlparse(resp.url).path.replace('/', '_')[-80:]}"
                    safe_name = safe_name[:200] + ".js"
                    with open(f"/tmp/vf_js/{safe_name}", "wb") as f:
                        f.write(body)
                    all_responses[resp.url] = {
                        "status": resp.status,
                        "ct": ct,
                        "body": body[:4000].decode("utf-8", errors="replace"),
                        "saved_to": f"/tmp/vf_js/{safe_name}",
                        "size": len(body),
                    }
                elif any(k in ct for k in ["json", "mpegurl"]):
                    body = (await resp.body())[:4000]
                    all_responses[resp.url] = {
                        "status": resp.status,
                        "ct": ct,
                        "body": body.decode("utf-8", errors="replace"),
                    }
            except Exception:
                pass

        page.on("response", lambda r: asyncio.create_task(cap_response(r)))

        # 1. Load page + capture initial state
        await page.goto(url, wait_until="domcontentloaded", timeout=20_000)

        # Initial HTML — search for any embedded URLs
        html = await page.content()
        with open("/tmp/vf_pre_play.html", "w") as f:
            f.write(html)
        url_hits: list[str] = []
        for marker in ["workers.dev", "playlist.m3u8", ".m3u8", "/cdn", "vidfast"]:
            for hit in _findall(html, marker):
                url_hits.append(hit)
        findings["initial_html_url_hits"] = url_hits[:50]

        # 2. Click play
        for _ in range(5):
            try:
                btn = await page.wait_for_selector("button.MuiBox-root", timeout=2_500)
                if btn:
                    await btn.click(force=True, timeout=2_000)
                    break
            except Exception:
                pass
            await asyncio.sleep(1)

        # Wait for player to settle
        await asyncio.sleep(8)

        # 3. Inspect window state for any url-shaped properties
        try:
            window_keys = await page.evaluate(
                """() => {
                    const dump = {};
                    // Look at top-level window properties for URL-shaped strings or arrays of objects
                    for (const key of Object.keys(window)) {
                        try {
                            const v = window[key];
                            if (typeof v === 'string' && (v.includes('m3u8') || v.includes('workers.dev'))) {
                                dump[key] = v.slice(0, 300);
                            }
                            if (typeof v === 'object' && v !== null) {
                                const j = JSON.stringify(v).slice(0, 600);
                                if (j.includes('m3u8') || j.includes('workers.dev') || j.includes('vEdge') || j.includes('vFast')) {
                                    dump[key] = j;
                                }
                            }
                        } catch {}
                    }
                    return dump;
                }"""
            )
            findings["initial_window_state"] = window_keys
        except Exception as e:
            findings["initial_window_state"] = {"error": str(e)}

        # 4. Per-server: snapshot current state, click, record what changed
        baseline_request_count = len(all_requests)
        baseline_video_src = await _video_src(page)

        for srv in SERVERS:
            before_count = len(all_requests)
            before_src = await _video_src(page)

            click_ok = await _click_server(page, srv)
            await asyncio.sleep(5)

            after_count = len(all_requests)
            after_src = await _video_src(page)

            new_requests = all_requests[before_count:]
            findings["per_server"].append(
                {
                    "server": srv,
                    "click_ok": click_ok,
                    "video_src_before": before_src[:200] if before_src else None,
                    "video_src_after": after_src[:200] if after_src else None,
                    "video_src_changed": before_src != after_src,
                    "new_requests_count": len(new_requests),
                    "new_requests": [
                        {
                            "method": r["method"],
                            "url": r["url"][:240],
                            "type": r["type"],
                        }
                        for r in new_requests
                    ][:20],
                }
            )

        await context.close()

    # Also include any json/m3u8/js response bodies that look interesting.
    interesting_bodies = []
    for url, resp in all_responses.items():
        body = resp["body"]
        if (
            "vEdge" in body
            or "vRapid" in body
            or "playlist.m3u8" in body
            or "workers.dev" in body
        ):
            interesting_bodies.append({"url": url[:240], "ct": resp["ct"], "body_excerpt": body[:1200]})
    findings["interesting_response_bodies"] = interesting_bodies[:15]

    out_path = "/tmp/vf_deep_recon.json"
    with open(out_path, "w") as f:
        json.dump(findings, f, indent=2)

    # Console summary
    print(f"# wrote {out_path}")
    print()
    print(f"## initial HTML URL hits ({len(findings['initial_html_url_hits'])})")
    for h in findings["initial_html_url_hits"][:6]:
        print(f"  {h}")
    print()
    print(f"## interesting response bodies ({len(findings.get('interesting_response_bodies', []))})")
    for b in findings.get("interesting_response_bodies", [])[:5]:
        print(f"  {b['url']}")
        print(f"    {b['body_excerpt'][:300]}")
    print()
    print("## per-server")
    for s in findings["per_server"]:
        ch = "→" if s["video_src_changed"] else "="
        print(
            f"  {s['server']:<8} click={s['click_ok']!s:<5} "
            f"src{ch} new_reqs={s['new_requests_count']}"
        )
        for r in s["new_requests"][:4]:
            print(f"    {r['method']:<5} {r['type']:<10} {r['url']}")


def _findall(html: str, marker: str) -> list[str]:
    """Return small windows of text around occurrences of `marker`."""
    out = []
    idx = 0
    for _ in range(20):
        i = html.find(marker, idx)
        if i < 0:
            break
        start = max(0, i - 80)
        end = min(len(html), i + 200)
        out.append(html[start:end].replace("\n", " "))
        idx = i + len(marker)
    return out


async def _video_src(page) -> str:
    try:
        return await page.evaluate(
            "() => { const v = document.querySelector('video'); return v ? (v.src || v.currentSrc || '') : ''; }"
        )
    except Exception:
        return ""


async def _click_server(page, server: str) -> bool:
    return bool(
        await page.evaluate(
            """(target) => {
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
                    row.scrollIntoView({ block: 'center' });
                    const fire = (el) => {
                        const opts = { bubbles: true, cancelable: true, view: window };
                        el.dispatchEvent(new PointerEvent('pointerdown', opts));
                        el.dispatchEvent(new MouseEvent('mousedown', opts));
                        el.dispatchEvent(new PointerEvent('pointerup', opts));
                        el.dispatchEvent(new MouseEvent('mouseup', opts));
                        el.dispatchEvent(new MouseEvent('click', opts));
                    };
                    fire(row); fire(container); fire(nameEl);
                    return true;
                }
                return false;
            }""",
            server,
        )
    )


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "https://vidfast.pro/movie/27205"
    asyncio.run(run(target))
