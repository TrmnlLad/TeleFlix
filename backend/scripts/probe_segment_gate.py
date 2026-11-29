"""Test theories for why segment fetches get a 63-byte stub:

Theory A — one-shot token: tokens valid for N uses (e.g., 1), the
   browser burns them by fetching, then any subsequent fetch (ours
   OR the browser's retry) returns the stub.

Theory B — session/IP binding: the CDN binds tokens to the IP/session
   that fetched the m3u8 originally. Browser m3u8 → browser IP gets
   real segments. Our m3u8 fetch → our IP gets real segments.

Theory C — TCP connection reuse: browser keeps the HTTP/2 connection
   alive and reuses it. Our fresh connection gets the stub.

Test: fetch the m3u8 from OUTSIDE (no browser involved), parse a
segment URL out of it, fetch the segment from OUTSIDE immediately
on the same client (potentially same HTTP/2 connection). If real
content → Theory A is wrong (segment didn't need browser session)
   AND Theory C might explain it (connection reuse).
If stub → both A and B remain possible.

Also test: fetch the m3u8 multiple times — if the SAME segment URL
appears with the SAME token, it's a stable signed URL, not session-
bound. If the token changes per m3u8 fetch, the binding is at m3u8-
fetch time.
"""
from __future__ import annotations

import asyncio
import sys
from typing import Any

import httpx
from curl_cffi import requests as cf_requests

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

M3U8_URL = sys.argv[1] if len(sys.argv) > 1 else (
    "https://sv2.ibra.lat/21/1a/21a447fa244.m3u8"
)
REFERER = "https://nupload.me/"


async def main() -> None:
    headers_base = {
        "User-Agent": DEFAULT_UA,
        "Referer": REFERER,
        "Accept": "*/*",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }

    print("=== Test 1: Fetch m3u8 fresh, then immediately fetch a segment from it")
    print("    (no browser involved — pure outside-of-browser flow)\n")

    # Use a single curl_cffi session for connection reuse.
    def cf_session() -> Any:
        return cf_requests.Session(impersonate="chrome131")

    sess = await asyncio.to_thread(cf_session)
    try:
        # First fetch the m3u8 to grab a fresh segment token.
        r1 = await asyncio.to_thread(
            sess.get, M3U8_URL, headers=headers_base, timeout=15.0
        )
        print(f"  m3u8 fetch: status={r1.status_code} size={len(r1.content)} ct={r1.headers.get('content-type', '')[:40]}")
        if r1.status_code != 200 or len(r1.content) < 1000:
            print("  m3u8 fetch failed — can't proceed")
            return

        body = r1.text
        # Some masters need to drill into a variant.
        seg_url: str | None = None
        media_text = body
        if "#EXT-X-STREAM-INF" in body:
            for line in body.splitlines():
                s = line.strip()
                if s and not s.startswith("#") and ".m3u8" in s:
                    variant_url = s if s.startswith("http") else _urljoin(M3U8_URL, s)
                    r_v = await asyncio.to_thread(
                        sess.get, variant_url, headers=headers_base, timeout=15.0
                    )
                    print(f"  variant fetch: status={r_v.status_code} size={len(r_v.content)} url={variant_url[:120]}")
                    if r_v.status_code == 200 and "#EXTM3U" in r_v.text:
                        media_text = r_v.text
                    break

        for line in media_text.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and (".ts" in s or ".m4s" in s):
                seg_url = s if s.startswith("http") else _urljoin(M3U8_URL, s)
                break

        if not seg_url:
            print("  no segment URL found in m3u8")
            return

        print(f"\n  picked segment: {seg_url[:140]}\n")

        # Test 1a — full segment fetch on SAME session (connection reuse)
        r2 = await asyncio.to_thread(
            sess.get, seg_url, headers=headers_base, timeout=15.0
        )
        print(f"  [1a] full GET, same session: status={r2.status_code} size={len(r2.content)} ct={r2.headers.get('content-type', '')[:40]} hex={r2.content[:8].hex()}")

        # Test 1b — range request on SAME session (mimics extractor's _validate_segment)
        h_range = dict(headers_base)
        h_range["Range"] = "bytes=0-8191"
        r3 = await asyncio.to_thread(
            sess.get, seg_url, headers=h_range, timeout=15.0
        )
        print(f"  [1b] range GET, same session:  status={r3.status_code} size={len(r3.content)} ct={r3.headers.get('content-type', '')[:40]} hex={r3.content[:8].hex()}")

        # Test 1c — full GET on FRESH session (no connection reuse)
        sess2 = await asyncio.to_thread(cf_session)
        try:
            r4 = await asyncio.to_thread(
                sess2.get, seg_url, headers=headers_base, timeout=15.0
            )
            print(f"  [1c] full GET, FRESH session: status={r4.status_code} size={len(r4.content)} ct={r4.headers.get('content-type', '')[:40]} hex={r4.content[:8].hex()}")
        finally:
            await asyncio.to_thread(sess2.close)

        # Test 1d — refetch the SAME segment URL after a small delay to
        # see if first-use was real and second is stub (one-shot theory)
        await asyncio.sleep(0.5)
        r5 = await asyncio.to_thread(
            sess.get, seg_url, headers=headers_base, timeout=15.0
        )
        print(f"  [1d] refetch same seg, same sess: status={r5.status_code} size={len(r5.content)} ct={r5.headers.get('content-type', '')[:40]} hex={r5.content[:8].hex()}")

        # Test 2 — fetch m3u8 AGAIN, do tokens change?
        print("\n=== Test 2: Refetch m3u8 — do segment tokens change?\n")
        r6 = await asyncio.to_thread(
            sess.get, M3U8_URL, headers=headers_base, timeout=15.0
        )
        new_body = r6.text
        new_media = new_body
        if "#EXT-X-STREAM-INF" in new_body:
            for line in new_body.splitlines():
                s = line.strip()
                if s and not s.startswith("#") and ".m3u8" in s:
                    variant_url2 = s if s.startswith("http") else _urljoin(M3U8_URL, s)
                    r_v2 = await asyncio.to_thread(
                        sess.get, variant_url2, headers=headers_base, timeout=15.0
                    )
                    if r_v2.status_code == 200:
                        new_media = r_v2.text
                    break
        new_seg: str | None = None
        for line in new_media.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and (".ts" in s or ".m4s" in s):
                new_seg = s if s.startswith("http") else _urljoin(M3U8_URL, s)
                break
        print(f"  original seg: {seg_url[:140]}")
        print(f"  new seg:      {(new_seg or '<none>')[:140]}")
        if seg_url == new_seg:
            print("  → SAME URL — tokens are stable (not session-bound to fetch time)")
        else:
            print("  → DIFFERENT — tokens regenerate per m3u8 fetch")
            if new_seg:
                r7 = await asyncio.to_thread(
                    sess.get, new_seg, headers=headers_base, timeout=15.0
                )
                print(f"  [2a] fetch new seg (first use): status={r7.status_code} size={len(r7.content)} hex={r7.content[:8].hex()}")

    finally:
        await asyncio.to_thread(sess.close)


def _urljoin(base: str, rel: str) -> str:
    from urllib.parse import urljoin
    return urljoin(base, rel)


if __name__ == "__main__":
    asyncio.run(main())
