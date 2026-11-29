"""VOE.sx extractor.

VOE is the most adversarial of the cuevana providers. They rotate
through ~12 alias domains and frequently change their obfuscation
scheme. We try, in order:

  1. follow `window.location.href = '...'` redirects (alias bouncers)
  2. Dean-Edwards unpacker (their older + still-common path)
  3. raw m3u8/source patterns in inline JSON
  4. base64-encoded source blob (newer variant — seen 2024+)
  5. multi-step rot-then-base64 decode (latest variant)

The whole thing is tolerant — if any step matches we return; if all
steps fail we raise so callers failover to another provider.
"""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import urlsplit

import httpx

from .base import DEFAULT_UA, ExtractedStream, ExtractorError, jsunpack_search

PROVIDER = "voe"

_REDIRECT_RES = [
    re.compile(r"window\.location\.href\s*=\s*['\"]([^'\"]+)['\"]"),
    re.compile(r"<meta\s+http-equiv=['\"]refresh['\"][^>]*url=([^'\"\s>]+)", re.IGNORECASE),
]

_M3U8_RES = [
    re.compile(r"""(?:'hls'|'file'|'source'|"hls"|"file"|"source")\s*:\s*['"](?P<url>https?://[^'"]+\.m3u8[^'"]*)['"]"""),
    re.compile(r"""(?P<url>https?://[^'"\s<>]+\.m3u8[^'"\s<>]*)"""),
]

_B64_BLOB_RE = re.compile(r"""var\s+(?:\w+)\s*=\s*['"]([A-Za-z0-9+/=]{100,})['"]""")

# VOE's "obfuscated JSON" path: prepend-junk-then-rot-then-b64. We try
# common rot offsets if the first decode doesn't yield JSON.
_ROT_OFFSETS = (0, 13, 3, 7)


def _try_b64_json(blob: str) -> dict | None:
    """Try plain base64 then several rot-based variants of voe's
    'a8b6c4_...' encoded JSON blob. Returns parsed dict on success."""
    candidates = [blob]
    # Strip non-b64 prefixes (some variants prepend 6-10 junk chars).
    for n in range(0, min(16, len(blob))):
        candidates.append(blob[n:])
    for cand in candidates:
        for rot in _ROT_OFFSETS:
            try:
                rotated = (
                    cand if rot == 0 else "".join(
                        chr((ord(c) - 65 + rot) % 26 + 65) if "A" <= c <= "Z"
                        else chr((ord(c) - 97 + rot) % 26 + 97) if "a" <= c <= "z"
                        else c
                        for c in cand
                    )
                )
                pad = "=" * (-len(rotated) % 4)
                decoded = base64.b64decode(rotated + pad, validate=False).decode(
                    "utf-8", errors="ignore"
                )
                if "{" in decoded and "}" in decoded:
                    obj = json.loads(decoded[decoded.index("{") : decoded.rindex("}") + 1])
                    if isinstance(obj, dict):
                        return obj
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
                continue
    return None


def _scan_m3u8(text: str) -> str | None:
    for pat in _M3U8_RES:
        m = pat.search(text)
        if m:
            return m.group("url")
    return None


async def extract(url: str, client: httpx.AsyncClient) -> ExtractedStream:
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://cuevana3.sc/",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }

    # Step 1: follow voe's alias-domain redirect chain. Limit to 4 hops
    # so a redirect loop can't hang the extractor.
    current = url
    html = ""
    for _ in range(4):
        try:
            r = await client.get(current, headers=headers, follow_redirects=True)
            r.raise_for_status()
        except httpx.HTTPError as e:
            raise ExtractorError(f"voe: upstream fetch failed: {e}") from e
        html = r.text
        # Anchor headers for follow-ups to the final host.
        host = f"{r.url.scheme}://{r.url.host}"
        headers["Referer"] = host + "/"
        next_url: str | None = None
        for rx in _REDIRECT_RES:
            rm = rx.search(html)
            if rm:
                candidate = rm.group(1)
                if candidate and candidate != current and "http" in candidate:
                    next_url = candidate
                    break
        if not next_url:
            break
        current = next_url

    # Step 2: try unpacking JSPacker + scanning.
    expanded = jsunpack_search(html)
    found = _scan_m3u8(expanded)
    if found:
        return ExtractedStream(
            url=found, kind="hls", referer="https://voe.sx/", provider=PROVIDER
        )

    # Step 3: try base64'd source blob.
    for bm in _B64_BLOB_RE.finditer(expanded):
        obj = _try_b64_json(bm.group(1))
        if not obj:
            continue
        for key in ("hls", "file", "source", "url"):
            val = obj.get(key)
            if isinstance(val, str) and ".m3u8" in val:
                return ExtractedStream(
                    url=val, kind="hls", referer="https://voe.sx/", provider=PROVIDER
                )

    # Step 4: last-ditch scan of raw HTML.
    found = _scan_m3u8(html)
    if found:
        return ExtractedStream(
            url=found, kind="hls", referer="https://voe.sx/", provider=PROVIDER
        )

    raise ExtractorError(
        f"voe: no m3u8 found at {urlsplit(current).netloc} ({len(html)} bytes)"
    )
