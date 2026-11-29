"""VidHide extractor — packed JS containing an HLS m3u8.

VidHide is JWPlayer-based like streamwish/filemoon; same packed-eval
unpacking yields the m3u8.
"""

from __future__ import annotations

import httpx

from ._packed import extract_packed_m3u8
from .base import ExtractedStream

PROVIDER = "vidhide"


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    return await extract_packed_m3u8(
        url=url,
        provider=PROVIDER,
        referer="https://vidhide.com/",
        client=client,
        extra_referers=("https://vidhidepre.com/", "https://vidhidefree.com/"),
    )
