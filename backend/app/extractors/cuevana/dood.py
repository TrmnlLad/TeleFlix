"""Doodstream extractor.

The /e/{id} page contains a `/pass_md5/{token}/{key}` URL hidden in
inline JS. GET-ing that URL with the embed-page as Referer returns the
CDN base as plain text. The final mp4 URL is:

    {base}{random_10_char}?token={key}&expiry={unix_ms}

Doodstream rotates host domains constantly (dood.la, doodstream.com,
d000d.com, dooodster.com, playmogo.com, …). We follow redirects so the
host we land on is the one we use for subsequent calls.
"""

from __future__ import annotations

import random
import re
import string
import time

import httpx

from .base import DEFAULT_UA, ExtractedStream, ExtractorError

PROVIDER = "doodstream"
_PASS_MD5_RE = re.compile(r"'(/pass_md5/[^']+)'")


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://cuevana3.sc/",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    r = await client.get(url, headers=headers, follow_redirects=True)
    r.raise_for_status()
    host = f"{r.url.scheme}://{r.url.host}"

    m = _PASS_MD5_RE.search(r.text)
    if not m:
        raise ExtractorError("dood: pass_md5 URL not found")
    pass_url = host + m.group(1)
    key = pass_url.rsplit("/", 1)[-1]

    pass_headers = {**headers, "Referer": str(r.url)}
    r2 = await client.get(pass_url, headers=pass_headers)
    r2.raise_for_status()
    base = r2.text.strip()
    if not base.startswith("http"):
        raise ExtractorError(f"dood: pass_md5 returned non-URL: {base[:80]!r}")

    suffix = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    expiry = int(time.time() * 1000)
    final = f"{base}{suffix}?token={key}&expiry={expiry}"

    return ExtractedStream(
        url=final,
        kind="mp4",
        referer=host + "/",
        provider=PROVIDER,
    )
