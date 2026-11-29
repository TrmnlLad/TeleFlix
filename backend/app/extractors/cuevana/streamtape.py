"""Streamtape extractor.

The /e/{id} page hides the video URL by splitting it across two strings
and re-joining at runtime:

    document.getElementById('xxx').innerHTML = '<prefix>' + ('<suffix>').substring(<n>)

The element id varies (robotlink, ideoolink, ideoloink, norobotlink…)
so we don't anchor on it. <prefix> is everything before the last few
hidden characters; <suffix> is the missing tail with a length-N junk
prefix. The final URL is `https:{prefix}{suffix[n:]}`.
"""

from __future__ import annotations

import re

import httpx

from .base import DEFAULT_UA, ExtractedStream, ExtractorError

PROVIDER = "streamtape"
_ROBOT_RE = re.compile(
    r"document\.getElementById\(['\"][^'\"]+['\"]\)\.innerHTML\s*=\s*"
    r"['\"](?P<prefix>[^'\"]+)['\"]\s*\+\s*"
    r"\(\s*['\"](?P<suffix>[^'\"]+)['\"]\s*\)\.substring\(\s*(?P<start>\d+)\s*\)",
    re.DOTALL,
)


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://cuevana3.sc/",
    }
    r = await client.get(url, headers=headers, follow_redirects=True)
    r.raise_for_status()

    m = _ROBOT_RE.search(r.text)
    if not m:
        raise ExtractorError("streamtape: prefix/suffix pattern not found")
    prefix = m.group("prefix")
    suffix = m.group("suffix")
    start = int(m.group("start"))
    if start >= len(suffix):
        raise ExtractorError("streamtape: substring start out of range")
    tail = suffix[start:]
    final = "https:" + prefix + tail
    # Streamtape often requires &stream=1 to return mp4 vs HTML player.
    if "stream=" not in final:
        joiner = "&" if "?" in final else "?"
        final = f"{final}{joiner}stream=1"

    return ExtractedStream(
        url=final,
        kind="mp4",
        referer="https://streamtape.com/",
        provider=PROVIDER,
    )
