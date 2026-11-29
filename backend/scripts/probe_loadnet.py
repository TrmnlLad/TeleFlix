"""Test Network.loadNetworkResource — does using Chrome's actual
network stack bypass the CDN gate?

If yes: we can build a clean browser-tunneled segment proxy.
If no: deeper architecture needed (DOM-based MSE-capture).
"""
import asyncio
import base64
import sys
from contextlib import suppress
from typing import Any

sys.path.insert(0, "/Users/chato/Desktop/TeleFlix/backend")

import nodriver as uc
from nodriver import cdp

SEG_URL = "https://sv2.ibra.lat/files/0/030855dbd85/video0.ts?m=FPc84f8KS87jdXNs91fOOQ&e=1895776532"


async def main() -> None:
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
    # First navigate to nupload to set up session state — same as the
    # extractor's flow. THEN ask loadNetworkResource to fetch the segment.
    tab = await browser.get("about:blank", new_tab=True)

    print("[1] Navigating tab to nupload.me to set up session state...", flush=True)
    await tab.get("https://nupload.me/watch/cllsyA71I3jz31IY9WGy7kz7KcX2j2zC2JLGLumr8PngFZ7kz71s")
    await asyncio.sleep(3.0)

    # Get the main frame_id (required by loadNetworkResource).
    ft = await tab.send(cdp.page.get_frame_tree())
    print(f"     ft type: {type(ft).__name__}")
    print(f"     ft repr: {repr(ft)[:200]}")
    # Frame attribute is `id_` (trailing underscore — `id` is a builtin).
    main_frame = ft.frame.id_
    print(f"     extracted frame_id={main_frame}")

    print("\n[2] Test A: loadNetworkResource (default opts)", flush=True)
    await _test(tab, SEG_URL, cdp.network.LoadNetworkResourceOptions(
        disable_cache=False, include_credentials=True,
    ), frame_id=main_frame)

    print("\n[3] Test B: loadNetworkResource disable_cache=True", flush=True)
    await _test(tab, SEG_URL, cdp.network.LoadNetworkResourceOptions(
        disable_cache=True, include_credentials=True,
    ), frame_id=main_frame)

    # Find a fresh segment from the live m3u8 in case the cached one is dead.
    print("\n[4] Test C: fetch fresh m3u8 + first segment via loadNetworkResource", flush=True)
    M3U8 = "https://sv2.ibra.lat/21/1a/21a447fa244.m3u8"
    bytes_m3u8 = await _load_resource(tab, M3U8, cdp.network.LoadNetworkResourceOptions(
        disable_cache=True, include_credentials=True,
    ), frame_id=main_frame)
    if bytes_m3u8:
        text = bytes_m3u8.decode("utf-8", errors="ignore")
        print(f"     m3u8 size={len(bytes_m3u8)} starts={text[:50]!r}")
        seg_url = None
        from urllib.parse import urljoin
        for line in text.splitlines():
            s = line.strip()
            if s and not s.startswith("#") and ".ts" in s:
                seg_url = s if s.startswith("http") else urljoin(M3U8, s)
                break
        if seg_url:
            print(f"     fresh seg: {seg_url[:140]}")
            await _test(tab, seg_url, cdp.network.LoadNetworkResourceOptions(
                disable_cache=True, include_credentials=True,
            ), frame_id=main_frame)

    await asyncio.sleep(1.0)
    with suppress(Exception):
        r = browser.stop()
        if hasattr(r, "__await__"):
            await r


async def _test(tab: Any, url: str, options: Any, frame_id: Any = None) -> None:
    data = await _load_resource(tab, url, options, frame_id=frame_id)
    if data is None:
        print("     ✗ load failed")
        return
    head = data[:8].hex()
    tag = "✓ REAL" if len(data) > 4096 and data[:1] == b"\x47" else (
        "✗ stub" if len(data) < 100 else "? unknown"
    )
    print(f"     {tag} size={len(data)} first8={head}")
    if len(data) > 100:
        # show ASCII preview if not video
        try:
            preview = data[:80].decode("utf-8", errors="replace")
            if "<html" in preview or "</" in preview:
                print(f"     preview={preview!r}")
        except Exception:
            pass


async def _load_resource(tab: Any, url: str, options: Any, *, frame_id: Any = None) -> bytes | None:
    try:
        result = await asyncio.wait_for(
            tab.send(cdp.network.load_network_resource(
                url=url, options=options, frame_id=frame_id
            )),
            timeout=15.0,
        )
    except Exception as e:
        print(f"     ✗ loadNetworkResource raised: {e}")
        return None

    success = getattr(result, "success", None)
    status = getattr(result, "http_status_code", None)
    stream = getattr(result, "stream", None)
    net_err = getattr(result, "net_error_name", None)
    print(f"     success={success} status={status} stream={'present' if stream else 'none'} net_err={net_err}")
    if not stream:
        return None

    chunks: list[bytes] = []
    while True:
        try:
            read = await asyncio.wait_for(
                tab.send(cdp.io.read(handle=stream, size=131072)),
                timeout=10.0,
            )
        except Exception as e:
            print(f"     ✗ io.read raised: {e}")
            break
        base64_encoded, data, eof = (None, "", False)
        if isinstance(read, tuple) and len(read) >= 3:
            base64_encoded, data, eof = read[0], read[1], read[2]
        if data:
            if base64_encoded:
                chunks.append(base64.b64decode(data))
            else:
                chunks.append(data.encode("utf-8", errors="ignore"))
        if eof:
            break

    with suppress(Exception):
        await tab.send(cdp.io.close(handle=stream))
    return b"".join(chunks)


if __name__ == "__main__":
    asyncio.run(main())
