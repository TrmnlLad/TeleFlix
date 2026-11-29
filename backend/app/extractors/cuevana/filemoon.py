"""Filemoon extractor — packed JS containing an HLS m3u8.

Filemoon's `/e/{id}` first returns a redirector page that posts back
to itself with `xhr=1`, then serves the player. follow_redirects=True
+ the right Referer is enough for the player HTML to come back on the
first GET in practice.
"""

from __future__ import annotations

import httpx

from ._packed import extract_packed_m3u8
from .base import ExtractedStream

PROVIDER = "filemoon"


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    return await extract_packed_m3u8(
        url=url,
        provider=PROVIDER,
        referer="https://filemoon.sx/",
        client=client,
        extra_referers=("https://filemoon.to/",),
    )
