"""Netu / waaw.to extractor.

Netu's embed page (/f/{id}) returns the player with sources either in
plain JS or behind a small packed-eval. Try both.
"""

from __future__ import annotations

import re

import httpx

from .base import DEFAULT_UA, ExtractedStream, ExtractorError, jsunpack_search

PROVIDER = "netu"

_SOURCE_RE = re.compile(
    r"""(?:file|src|source)\s*:\s*['"](https?://[^'"]+\.(?:m3u8|mp4)[^'"]*)['"]""",
)


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://cuevana3.sc/",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    r = await client.get(url, headers=headers, follow_redirects=True)
    r.raise_for_status()
    host = f"{r.url.scheme}://{r.url.host}"

    expanded = jsunpack_search(r.text)
    m = _SOURCE_RE.search(expanded) or _SOURCE_RE.search(r.text)
    if not m:
        raise ExtractorError(f"netu: source not found at {r.url.host}")
    src = m.group(1)
    kind = "hls" if ".m3u8" in src else "mp4"
    return ExtractedStream(
        url=src,
        kind=kind,
        referer=host + "/",
        provider=PROVIDER,
    )
