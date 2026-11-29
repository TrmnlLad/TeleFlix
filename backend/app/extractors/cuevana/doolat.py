"""doo.lat fakeplayer.php decoder.

Cuevana wraps movie embeds through `https://doo.lat/fakeplayer.php?h=034_…`.
The `h=` parameter is decoded SERVER-SIDE by doo.lat's PHP — they emit
the underlying provider URL as a plain JS variable in the response:

    var url = 'https://streamwish.to/e/6rvg3huewcbo';

There's no encryption, no ad video to wait through, no click-to-skip.
The 8-second "Redireccionando en X segundos" countdown is just a
`setInterval` before `window.location.href = url` — and they put the
final URL in the HTML BEFORE the countdown starts. Just scrape it.

This bypasses doo.lat entirely: we never render their page, never
see their ads, never trigger window.open popups. After decoding we
pass the underlying provider URL straight to the standard browser
extractor — same code path that handles direct series embeds.
"""

from __future__ import annotations

import re

import httpx

from .base import DEFAULT_UA

DOOLAT_HOST = "doo.lat"

# `var url = "https://…";` — exact pattern from the response HTML.
# Their script sometimes uses single quotes, sometimes double; the
# whitespace around `=` varies; we anchor on `var url` to avoid the
# false-positive `var refererData = …` and similar.
_URL_VAR_RE = re.compile(
    r"""var\s+url\s*=\s*['"](?P<url>https?://[^'"]+)['"]""",
    re.IGNORECASE,
)


def is_doolat_url(url: str) -> bool:
    """True when the URL is a doo.lat wrapper we should decode."""
    return DOOLAT_HOST in url and "fakeplayer" in url


async def decode_doolat(
    doolat_url: str,
    client: httpx.AsyncClient,
) -> str | None:
    """Decode a doo.lat fakeplayer URL → underlying provider embed URL.

    Returns None if doo.lat returned an unexpected body or the URL
    pattern isn't present (rare; usually the wrapper has been updated).
    Caller should fall back to navigating the wrapper in a browser.
    """
    headers = {
        "User-Agent": DEFAULT_UA,
        "Referer": "https://cuevana3.sc/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
    }
    r = await client.get(doolat_url, headers=headers, follow_redirects=True)
    r.raise_for_status()
    m = _URL_VAR_RE.search(r.text)
    if not m:
        return None
    decoded = m.group("url")
    # Sanity check — doo.lat's redirect target should be a known
    # provider host, NOT another doo.lat URL (would be a loop).
    if DOOLAT_HOST in decoded:
        return None
    return decoded
