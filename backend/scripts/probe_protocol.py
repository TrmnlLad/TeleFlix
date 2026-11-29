"""What protocol does Chrome use for nupload's CDN? h2 vs h3 matters."""
import asyncio
import sys
from contextlib import suppress
from typing import Any

sys.path.insert(0, "/Users/chato/Desktop/TeleFlix/backend")
import nodriver as uc
from nodriver import cdp


async def main() -> None:
    responses: list[dict[str, Any]] = []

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

    def on_resp(event: Any) -> None:
        with suppress(Exception):
            r = event.response
            url = r.url
            if ".ts" not in url.lower() and ".m3u8" not in url.lower():
                return
            responses.append({
                "url": url[:120],
                "protocol": getattr(r, "protocol", None),
                "status": getattr(r, "status", None),
                "remote_ip": getattr(r, "remote_ip_address", None),
                "remote_port": getattr(r, "remote_port", None),
                "alpn": getattr(r, "alpn_negotiated_protocol", None),
                "from_disk_cache": getattr(r, "from_disk_cache", None),
            })

    tab.add_handler(cdp.network.ResponseReceived, on_resp)

    await tab.get("https://nupload.me/watch/cllsyA71I3jz31IY9WGy7kz7KcX2j2zC2JLGLumr8PngFZ7kz71s")
    await asyncio.sleep(2.0)
    with suppress(Exception):
        elem = await tab.select("video")
        if elem:
            await elem.click()
    await asyncio.sleep(15.0)

    # Group by host
    by_host: dict[str, list[dict[str, Any]]] = {}
    for r in responses:
        host = r["url"].split("/")[2] if "//" in r["url"] else "?"
        by_host.setdefault(host, []).append(r)

    print(f"\nResponses captured: {len(responses)}\n")
    for host, items in by_host.items():
        print(f"--- {host} ({len(items)} reqs)")
        # Print first 2 of each host to compare
        for r in items[:2]:
            print(f"    protocol={r['protocol']!r:8} alpn={r['alpn']!r:8} remote={r['remote_ip']}:{r['remote_port']} status={r['status']}")
            print(f"    url={r['url']}")
        print()

    with suppress(Exception):
        res = browser.stop()
        if hasattr(res, "__await__"):
            await res


if __name__ == "__main__":
    asyncio.run(main())
