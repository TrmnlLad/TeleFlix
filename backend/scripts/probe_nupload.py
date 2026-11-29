"""Reverse-engineer probe: why does nupload.me's player serve real
content while our extractor captures a DMCA stub?

Strategy:
  1. Open the nupload URL in nodriver (full Chrome, no stealth gaps).
  2. Capture EVERY m3u8 request fired (not just the first).
  3. Snapshot full headers for each — Referer, Origin, Cookie, sec-*.
  4. From INSIDE the page, fetch each m3u8 via JS `fetch()` and report
     `byteLength`. This is what the player itself effectively does.
  5. From OUTSIDE (curl_cffi via http_get), fetch each m3u8 with the
     SAME captured headers and report `len(content)`.
  6. Diff the two to identify which header / cookie / mechanism makes
     the difference.

If in-browser fetch returns 500KB+ but our curl_cffi returns 63 bytes
with the same headers, the gate is IP-based (CDN binds to client IP
or geo). If in-browser ALSO returns 63 bytes, then nupload's "player"
isn't actually playing real content from the m3u8 we captured — it's
loading the real stream from a DIFFERENT URL we haven't found yet.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from contextlib import suppress
from typing import Any

import httpx
from curl_cffi import requests as cf_requests

# Run from backend root: `.venv/bin/python scripts/probe_nupload.py <url>`
sys.path.insert(0, "/Users/chato/Desktop/TeleFlix/backend")

import nodriver as uc  # noqa: E402
from nodriver import cdp  # noqa: E402

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TARGET_URL = sys.argv[1] if len(sys.argv) > 1 else (
    "https://nupload.me/watch/cllsyA71I3jz31IY9WGy7kz7KcX2j2zC2JLGLumr8PngFZ7kz71s"
)


async def main() -> None:
    captured: list[dict[str, Any]] = []  # {url, type, headers, ts}
    seen_urls: set[str] = set()

    browser = await uc.start(
        headless=False,
        browser_args=[
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-position=-2000,-2000",
            "--window-size=1280,720",
        ],
    )

    tab = await browser.get("about:blank", new_tab=True)
    await tab.send(cdp.network.enable())

    def on_req(event: Any) -> None:
        with suppress(Exception):
            req = event.request
            u = req.url
            lower = u.lower().split("?", 1)[0]
            is_m3u8 = lower.endswith(".m3u8") or "/master.m3u8" in lower or "/playlist.m3u8" in lower
            is_ts = lower.endswith(".ts")
            if is_m3u8 or is_ts:
                if u in seen_urls and is_ts:
                    return  # de-dupe ts noise
                seen_urls.add(u)
                captured.append({
                    "url": u,
                    "type": "m3u8" if is_m3u8 else "ts",
                    "headers": dict(req.headers or {}),
                    "ts": time.time(),
                    "request_id": event.request_id,
                })

    tab.add_handler(cdp.network.RequestWillBeSent, on_req)

    print(f"\n[1] Navigating to: {TARGET_URL}", flush=True)
    await tab.get(TARGET_URL)
    print("[2] Waiting 25s for player to load + start streaming…", flush=True)
    # Nudge play
    await asyncio.sleep(2.0)
    with suppress(Exception):
        elem = await tab.select("video")
        if elem:
            await elem.click()
    with suppress(Exception):
        await tab.evaluate("document.body && document.body.click()")
    await asyncio.sleep(23.0)

    m3u8_reqs = [c for c in captured if c["type"] == "m3u8"]
    ts_reqs = [c for c in captured if c["type"] == "ts"]
    print(f"\n[3] Captured {len(m3u8_reqs)} m3u8 requests + {len(ts_reqs)} ts requests", flush=True)

    # For each captured m3u8, fetch from inside the page (using fetch with
    # cache: 'force-cache' so we hit the browser's HTTP cache) and report
    # byteLength. Compare to outside via curl_cffi.
    print("\n[4] Per-m3u8 dump (in-browser fetch vs outside fetch):", flush=True)

    # Snapshot cookies from the tab for outside-fetch comparison.
    cookie_dump_resp = await tab.send(cdp.network.get_all_cookies())
    cookie_list = cookie_dump_resp or []
    cookie_dict: dict[str, str] = {}
    for c in cookie_list:
        name = getattr(c, "name", None)
        value = getattr(c, "value", None)
        domain = (getattr(c, "domain", "") or "").lstrip(".")
        if name and value is not None:
            cookie_dict.setdefault(domain, "")
            # Don't merge across domains; print per-host below.

    cookies_by_host: dict[str, dict[str, str]] = {}
    for c in cookie_list:
        name = getattr(c, "name", None)
        value = getattr(c, "value", None)
        domain = (getattr(c, "domain", "") or "").lstrip(".")
        if name and value is not None:
            cookies_by_host.setdefault(domain, {})[name] = value

    for i, req in enumerate(m3u8_reqs):
        url = req["url"]
        host = url.split("/")[2]
        h = req["headers"]
        print(f"\n  [{i}] {url[:140]}", flush=True)
        print(f"        Referer:   {h.get('Referer') or h.get('referer', '(none)')}", flush=True)
        print(f"        Origin:    {h.get('Origin') or h.get('origin', '(none)')}", flush=True)
        print(f"        User-Agent: {(h.get('User-Agent') or h.get('user-agent', ''))[:60]}", flush=True)
        sec_fetch = {k: v for k, v in h.items() if k.lower().startswith("sec-fetch")}
        if sec_fetch:
            print(f"        sec-fetch:  {sec_fetch}", flush=True)

        host_cookies = cookies_by_host.get(host, {})
        replay_headers = {
            k: v for k, v in h.items()
            if not k.startswith(":") and k.lower() not in {
                "host", "content-length", "connection"
            }
        }
        replay_size = await _outside_fetch_size(url, replay_headers, host_cookies)
        print(f"        outside httpx (replayed): {replay_size}", flush=True)
        cf_size = await _outside_cffi_fetch_size(url, replay_headers, host_cookies)
        print(f"        outside curl_cffi (replayed): {cf_size}", flush=True)

    # --- KEY TEST: pick a real .ts and test it three ways ---
    if ts_reqs:
        print("\n[5] Segment-level probe (THIS is where extractor fails):", flush=True)
        # Take a segment from the middle of the playlist — not the very
        # first (which might be a placeholder) and not the very last
        # (which might 404 if stream is still being assembled).
        target_idx = min(5, len(ts_reqs) - 1)
        seg_req = ts_reqs[target_idx]
        seg_url = seg_req["url"]
        seg_h = seg_req["headers"]
        host = seg_url.split("/")[2]
        print(f"   target .ts ({target_idx}/{len(ts_reqs)}): {seg_url[:140]}", flush=True)
        print(f"     Referer (browser used): {seg_h.get('Referer') or seg_h.get('referer', '(none)')}", flush=True)
        print(f"     Origin  (browser used): {seg_h.get('Origin') or seg_h.get('origin', '(none)')}", flush=True)
        for k in ("sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user"):
            if any(kk.lower() == k for kk in seg_h):
                v = next(vv for kk, vv in seg_h.items() if kk.lower() == k)
                print(f"     {k:18}: {v}", flush=True)

        seg_cookies = cookies_by_host.get(host, {})
        seg_replay = {
            k: v for k, v in seg_h.items()
            if not k.startswith(":") and k.lower() not in {
                "host", "content-length", "connection"
            }
        }

        # Test 1: outside httpx with replayed headers + cookies
        size1 = await _outside_fetch_size(seg_url, seg_replay, seg_cookies)
        print(f"\n     [a] httpx (replay all headers + cookies): {size1}", flush=True)

        # Test 2: outside curl_cffi with replayed headers
        size2 = await _outside_cffi_fetch_size(seg_url, seg_replay, seg_cookies)
        print(f"     [b] curl_cffi chrome131 (replay headers): {size2}", flush=True)

        # Test 3: minimal-headers outside fetch (just UA + referer the
        # extractor currently uses — this is what _validate_segment does)
        minimal = {
            "User-Agent": DEFAULT_UA,
            "Referer": "https://nupload.me/",
            "Accept": "*/*",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        }
        size3 = await _outside_cffi_fetch_size(seg_url, minimal, {})
        print(f"     [c] curl_cffi MINIMAL (extractor's current set): {size3}", flush=True)

        # Test 4: range request (mimics _validate_segment exactly)
        range_h = dict(minimal)
        range_h["Range"] = "bytes=0-8191"
        size4 = await _outside_cffi_fetch_size(seg_url, range_h, {})
        print(f"     [d] curl_cffi MINIMAL + Range 0-8191: {size4}", flush=True)

        # Test 5: in-browser fetch (likely CORS-blocked but tells us
        # if the request even reaches the CDN as same-origin)
        in_browser_seg = await _in_browser_fetch_size(tab, seg_url)
        print(f"     [e] in-browser fetch: {in_browser_seg}", flush=True)

    # Cookie set summary
    print("\n[6] Cookies per host (in-browser):", flush=True)
    for host_, jar in cookies_by_host.items():
        print(f"   {host_}: {list(jar.keys())[:6]}", flush=True)

    await asyncio.sleep(2.0)
    with suppress(Exception):
        result = browser.stop()
        if hasattr(result, "__await__"):
            await result


async def _in_browser_fetch_size(tab: Any, url: str) -> str:
    js = (
        "(async () => {\n"
        f"  try {{\n"
        f"    const r = await fetch({json.dumps(url)}, {{credentials: 'include', cache: 'no-store'}});\n"
        f"    const b = await r.arrayBuffer();\n"
        f"    return JSON.stringify({{status: r.status, size: b.byteLength, ct: r.headers.get('content-type') || ''}});\n"
        f"  }} catch (e) {{\n"
        f"    return 'err:' + (e && e.message || e);\n"
        f"  }}\n"
        f"}})()"
    )
    try:
        return await asyncio.wait_for(tab.evaluate(js, await_promise=True), timeout=10.0)
    except Exception as e:
        return f"exc:{e}"


async def _outside_fetch_size(
    url: str, headers: dict[str, str], cookies: dict[str, str]
) -> str:
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            r = await client.get(url, headers=headers, cookies=cookies)
        body_hex = r.content[:16].hex() if r.content else ""
        return f"status={r.status_code} size={len(r.content)} ct={r.headers.get('content-type', '')[:40]} hex0={body_hex}"
    except Exception as e:
        return f"exc:{e}"


async def _outside_cffi_fetch_size(
    url: str, headers: dict[str, str], cookies: dict[str, str]
) -> str:
    """curl_cffi with Chrome 131 TLS fingerprint impersonation."""
    def _do() -> Any:
        return cf_requests.get(
            url,
            headers=headers,
            cookies=cookies,
            impersonate="chrome131",
            timeout=15.0,
            allow_redirects=True,
        )
    try:
        r = await asyncio.to_thread(_do)
        body_hex = r.content[:16].hex() if r.content else ""
        return f"status={r.status_code} size={len(r.content)} ct={r.headers.get('content-type', '')[:40]} hex0={body_hex}"
    except Exception as e:
        return f"exc:{e}"


if __name__ == "__main__":
    asyncio.run(main())
