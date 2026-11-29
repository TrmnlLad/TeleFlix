"""Test whether nodriver can read .ts segment bodies via CDP
Network.getResponseBody — i.e., can we tunnel segment fetches through
the live browser as a workaround for the CDN's anti-bot gate?

Findings drive the architectural decision:
  - If main-frame .ts → getResponseBody returns bytes → we can build a
    "nodriver-tunneled" stream proxy. Architecture: keep a nodriver
    tab open with the page playing, the user's player asks our proxy
    for segments, proxy reads them out of the browser's network buffer.
  - If iframe-isolated → getResponseBody fails like the cuevana case.
    Need a different approach (e.g., MediaSource buffer extraction,
    headless puppeteering a fetch tab on sv2.ibra.lat origin, etc.).
"""

from __future__ import annotations

import asyncio
import sys
import time
from contextlib import suppress
from typing import Any

sys.path.insert(0, "/Users/chato/Desktop/TeleFlix/backend")

import nodriver as uc
from nodriver import cdp

TARGET = sys.argv[1] if len(sys.argv) > 1 else (
    "https://nupload.me/watch/cllsyA71I3jz31IY9WGy7kz7KcX2j2zC2JLGLumr8PngFZ7kz71s"
)


async def main() -> None:
    # Track per-request-id metadata as we see them.
    segment_reqs: dict[str, dict[str, Any]] = {}
    loading_finished_ids: set[str] = set()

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
            u = event.request.url
            lower = u.lower().split("?", 1)[0]
            if lower.endswith(".ts") or lower.endswith(".m3u8"):
                segment_reqs[event.request_id] = {
                    "url": u,
                    "type": "m3u8" if ".m3u8" in lower else "ts",
                    "ts": time.time(),
                }

    def on_finished(event: Any) -> None:
        with suppress(Exception):
            loading_finished_ids.add(event.request_id)

    tab.add_handler(cdp.network.RequestWillBeSent, on_req)
    tab.add_handler(cdp.network.LoadingFinished, on_finished)

    print(f"[1] Navigating to {TARGET}", flush=True)
    await tab.get(TARGET)
    print("[2] Letting player run for 20s", flush=True)
    await asyncio.sleep(2.0)
    with suppress(Exception):
        elem = await tab.select("video")
        if elem:
            await elem.click()
    with suppress(Exception):
        await tab.evaluate("document.body && document.body.click()")
    await asyncio.sleep(18.0)

    ts_ids = {rid: meta for rid, meta in segment_reqs.items() if meta["type"] == "ts"}
    print(f"\n[3] Captured {len(ts_ids)} .ts requests (try getResponseBody on first 5)\n", flush=True)

    # Try getResponseBody on the first 5 captured segments regardless
    # of whether we saw LoadingFinished — bypass that filter, see if
    # CDP knows about the bodies at all.
    tested = 0
    for rid, meta in ts_ids.items():
        tested += 1
        if tested > 5:
            break
        url = meta["url"]
        print(f"  --- getResponseBody({rid}) for {url[:120]}", flush=True)
        try:
            result = await asyncio.wait_for(
                tab.send(cdp.network.get_response_body(request_id=rid)),
                timeout=5.0,
            )
            body_str = ""
            base64_encoded = False
            if isinstance(result, tuple) and len(result) >= 2:
                body_str = result[0] if isinstance(result[0], str) else ""
                base64_encoded = bool(result[1])
            elif isinstance(result, dict):
                body_str = str(result.get("body", ""))
                base64_encoded = bool(result.get("base64Encoded"))
            import base64 as _b64
            if base64_encoded:
                raw = _b64.b64decode(body_str)
            else:
                raw = body_str.encode("utf-8", errors="ignore")
            print(f"      ✓ got {len(raw)} bytes, first 8 hex={raw[:8].hex()} (0x47 == real MPEG-TS sync)", flush=True)
        except Exception as e:
            print(f"      ✗ failed: {e}", flush=True)

    # Also check frame tree — was the player in main frame or iframe?
    print("\n[4] Frame tree (where does the player live?)", flush=True)
    with suppress(Exception):
        ft = await tab.send(cdp.page.get_frame_tree())
        # ft is FrameTree dataclass
        _print_frame(ft, indent=0)

    await asyncio.sleep(1.0)
    with suppress(Exception):
        r = browser.stop()
        if hasattr(r, "__await__"):
            await r


def _print_frame(node: Any, indent: int) -> None:
    f = getattr(node, "frame", None)
    if f is None and isinstance(node, dict):
        f = node.get("frame")
    if f is not None:
        url = getattr(f, "url", None) or (f.get("url") if isinstance(f, dict) else "")
        print(f"  {'  ' * indent}- {url[:120]}")
    children = getattr(node, "child_frames", None) or (
        node.get("childFrames") if isinstance(node, dict) else None
    )
    for ch in children or []:
        _print_frame(ch, indent + 1)


if __name__ == "__main__":
    asyncio.run(main())
