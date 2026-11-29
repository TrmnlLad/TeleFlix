"""Sweep TLS impersonation profiles to find one nupload's CDN accepts."""
import asyncio
import sys

from curl_cffi import requests as cf_requests

# Fresh m3u8 we know returns 27 KB on chrome131 impersonation
M3U8 = "https://sv2.ibra.lat/21/1a/21a447fa244.m3u8"
REFERER = "https://nupload.me/"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PROFILES = [
    "chrome99", "chrome100", "chrome101", "chrome104", "chrome107",
    "chrome110", "chrome116", "chrome119", "chrome120", "chrome123",
    "chrome124", "chrome131", "chrome133a", "chrome136",
    "safari17_0", "safari17_2_ios", "safari18_0",
    "firefox133", "firefox135",
]


async def main() -> None:
    # 1. Get a fresh segment URL via curl_cffi chrome131 (known to work for m3u8)
    sess = cf_requests.Session(impersonate="chrome131")
    headers = {"User-Agent": UA, "Referer": REFERER, "Accept": "*/*"}
    m3u8 = await asyncio.to_thread(sess.get, M3U8, headers=headers, timeout=15.0)
    if m3u8.status_code != 200 or len(m3u8.content) < 1000:
        print(f"m3u8 fetch failed: {m3u8.status_code} {len(m3u8.content)}")
        return
    seg_line = next(
        (l.strip() for l in m3u8.text.splitlines()
         if l.strip() and not l.strip().startswith("#") and ".ts" in l),
        None,
    )
    if not seg_line:
        print("no .ts in m3u8")
        return
    from urllib.parse import urljoin
    seg_url = seg_line if seg_line.startswith("http") else urljoin(M3U8, seg_line)
    print(f"segment: {seg_url[:140]}\n")

    for prof in PROFILES:
        try:
            s2 = cf_requests.Session(impersonate=prof)
            r = await asyncio.to_thread(s2.get, seg_url, headers=headers, timeout=15.0)
            size = len(r.content)
            tag = "✓ REAL" if size > 4096 else "✗ stub"
            print(f"  {prof:18}  {tag}  status={r.status_code} size={size:>7} ct={r.headers.get('content-type','')[:30]}")
        except Exception as e:
            print(f"  {prof:18}  ✗ exception: {str(e)[:80]}")


if __name__ == "__main__":
    asyncio.run(main())
