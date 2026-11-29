"""Shared extractor for any provider that uses Dean-Edwards-packed JS
holding a `sources: [{file: "https://...m3u8"}]` blob.

streamwish, filemoon, vidhide all follow this template (their JS bundle
is built from the same upstream JWPlayer + clappr fork). Each provider
just instantiates this helper with its own Referer + provider tag.
"""

from __future__ import annotations

import re
from typing import Iterable

import httpx

from .base import DEFAULT_UA, ExtractedStream, ExtractorError, jsunpack_search

# Match the m3u8 inside `file:"…"`, `sources:[{file:"…"}]`, or even
# raw quoted URLs. Anchored on .m3u8 so we don't catch ad URLs.
_M3U8_RE = re.compile(
    r"""['"]\s*file\s*['"]?\s*:\s*['"](?P<url>https?://[^'"]+\.m3u8[^'"]*)['"]"""
    r"|"
    r"""(?P<bare>https?://[^'"\s<>]+\.m3u8[^'"\s<>]*)""",
)


def _find_m3u8(text: str) -> str | None:
    for m in _M3U8_RE.finditer(text):
        url = m.group("url") or m.group("bare")
        if url:
            return url
    return None


async def extract_packed_m3u8(
    *,
    url: str,
    provider: str,
    referer: str,
    client: httpx.AsyncClient,
    extra_referers: Iterable[str] = (),
) -> ExtractedStream:
    """Fetch `url`, unpack any JSPacker'd content, find the m3u8.

    `referer` is the value to send upstream AND to bake into the
    returned ExtractedStream (so segment proxy fetches use it too).
    `extra_referers` are additional referers to try if the first one
    returns an empty page (some hosts UA/Referer-gate).
    """
    last_html = ""
    for ref in [referer, "https://cuevana3.sc/", *extra_referers]:
        headers = {
            "User-Agent": DEFAULT_UA,
            "Referer": ref,
            "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
        }
        try:
            r = await client.get(url, headers=headers, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError:
            continue
        last_html = r.text
        # Successful fetches usually include the packed eval — short-circuit.
        if "eval(function(p,a,c,k,e,d)" in last_html or "m3u8" in last_html:
            break

    if not last_html:
        raise ExtractorError(f"{provider}: upstream returned empty body")

    expanded = jsunpack_search(last_html)
    found = _find_m3u8(expanded)
    if not found:
        raise ExtractorError(f"{provider}: m3u8 not found in {len(expanded)}-char body")

    return ExtractedStream(
        url=found,
        kind="hls",
        referer=referer,
        provider=provider,
    )
