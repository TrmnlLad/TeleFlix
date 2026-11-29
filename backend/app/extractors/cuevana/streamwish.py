"""StreamWish extractor — packed JS containing an HLS m3u8.

Streamwish currently serves embeds from streamwish.to (also seen:
strwish.com, swhoi.com, hglink.to and a rotating set of mirrors). We
trust the embed URL we got from cuevana and follow redirects.
"""

from __future__ import annotations

import httpx

from ._packed import extract_packed_m3u8
from .base import ExtractedStream

PROVIDER = "streamwish"


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    return await extract_packed_m3u8(
        url=url,
        provider=PROVIDER,
        referer="https://streamwish.to/",
        client=client,
    )
