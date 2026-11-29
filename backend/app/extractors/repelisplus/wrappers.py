"""Decode repelisplus's provider-wrapper URLs into their inner real
provider URL — pure HTTP via `client.http_get`.

repelisplus chains wrappers around the real player. We've reverse-
engineered each wrapper to find where it embeds the inner URL in
plain HTML (the same trick that cracked doo.lat):

  - `nupload.me/iframe/?url=...`       — HTML contains `<iframe src="https://latlat.xyz/e/{id}">`
  - `nupload.me/watch/{id}`            — typically has a packed JS with hls source
  - `latlat.xyz/e/{id}`                — HTML contains m3u8 URL in plain text

Returns either a fully-resolved m3u8 URL (skip patchright entirely)
or a deeper provider URL the caller can hand to patchright network
capture as a last step.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.logging_config import get_logger

from .client import http_get

log = get_logger(__name__)

_IFRAME_SRC_RE = re.compile(
    r'<iframe[^>]*src="(https?://[^"]+)"', re.IGNORECASE
)
_M3U8_IN_HTML_RE = re.compile(
    r'(https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*)'
)
_HLS_SOURCE_KEY_RE = re.compile(
    r"""['"]?(?:file|src|hls|source)['"]?\s*[:=]\s*['"](https?://[^'"]+\.m3u8[^'"]*)""",
    re.IGNORECASE,
)


class WrapperResolution:
    """Result of resolving a wrapper URL one level deeper.

    `kind` = "m3u8" → `url` is a playable manifest; pass it to the proxy.
    `kind` = "wrapper" → `url` is the next-level wrapper to re-resolve.
    `kind` = "browser" → fall back to patchright-driven extraction.
    """

    def __init__(self, kind: str, url: str, referer: str):
        self.kind = kind
        self.url = url
        self.referer = referer

    def __repr__(self) -> str:
        return f"WrapperResolution(kind={self.kind}, url={self.url[:80]!r})"


async def resolve_one_hop(url: str, *, referer: str) -> WrapperResolution:
    """Fetch `url`'s HTML and return what we found.

    `referer` is what to send on the next hop (typically inherited
    from the caller and updated to this URL's host as we descend).
    """
    host = (urlsplit(url).hostname or "").lower()
    # CF only protects repelisplus.buzz itself; nupload/latlat are not
    # behind CF. Pass `needs_cf=False` to skip the cookie warm step.
    needs_cf = "repelisplus.buzz" in host
    r = await http_get(url, referer=referer, needs_cf=needs_cf)
    if r.status_code != 200:
        log.warning("wrapper_status_not_200", url=url[:120], status=r.status_code)
        # Hand off to patchright — it has Chrome's TLS stack +
        # JS engine, which sometimes succeeds where curl_cffi 403s.
        return WrapperResolution("browser", url, referer)
    body = r.text

    # nupload.me/iframe/ embeds the next-level URL via <iframe src=>.
    if "nupload.me" in host:
        m = _IFRAME_SRC_RE.search(body)
        if m:
            inner = m.group(1)
            log.info("wrapper_nupload_inner", inner=inner[:120])
            # Recurse — latlat.xyz is typically next.
            next_host = (urlsplit(inner).hostname or "").lower()
            new_ref = f"https://{host}/"
            return await resolve_one_hop(inner, referer=new_ref)

    # latlat.xyz / generic player page — look for an HLS source.
    for pat in (_HLS_SOURCE_KEY_RE, _M3U8_IN_HTML_RE):
        m = pat.search(body)
        if m:
            m3u8_url = m.group(1) if pat is _M3U8_IN_HTML_RE else m.group(1)
            # Don't accept obvious placeholders.
            if "no_video" in m3u8_url or "127.0.0.1" in m3u8_url:
                continue
            log.info("wrapper_found_m3u8", url=m3u8_url[:140], host=host)
            return WrapperResolution(
                "m3u8", m3u8_url, referer=f"https://{host}/"
            )

    # No m3u8 in static HTML — JS likely constructs it. Hand to
    # patchright which can run the JS + capture from network.
    log.info("wrapper_no_static_m3u8", url=url[:120])
    return WrapperResolution("browser", url, referer)


async def resolve_to_stream(provider_url: str) -> WrapperResolution:
    """Descend wrappers from a top-level provider URL until we get
    an `m3u8` or have to defer to `browser`. Caps at 4 hops to keep
    pathological wrappers from looping us."""
    cur_url = provider_url
    cur_ref = "https://repelisplus.buzz/"
    for _ in range(4):
        res = await resolve_one_hop(cur_url, referer=cur_ref)
        if res.kind in ("m3u8", "browser"):
            return res
        cur_url, cur_ref = res.url, res.referer
    return WrapperResolution("browser", cur_url, cur_ref)
