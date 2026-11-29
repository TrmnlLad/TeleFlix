"""Scrape pelisplushd's player tabs via curl_cffi (CF cookie from client.py).

Page shape (verified 2026-07-22 on /serie/la-familia-peluche/temporada/1/capitulo/2):

    <ul class="TbVideoNv nav nav-tabs" role="tablist">
      <li role="presentation" data-id="1"><a href="#option1">SBFast</a></li>
      <li role="presentation" data-id="2"><a href="#option2">Uqload</a></li>
      <li role="presentation" data-id="3"><a href="#option3">DoodStream</a></li>
    </ul>
    <div id="link_url">
      <span lid="1" url="https://pelistop.co/embed-xxxx.html"></span>
      <span lid="2" url="https://uqload.com/embed-xxxx.html"></span>
      <span lid="3" url="https://dood.to/e/xxxx"></span>
    </div>

Two joined structures: `#link_url > span[lid]` holds the URLs, the tab list
holds the human label. `lid` ↔ `data-id` is the join key. The URLs are plain
attributes (no base64, unlike repelisplus's `data-server`), so no decode step.

Audio language is a property of the PAGE, not the individual embed — the tab
labels are server names only. It is read from the <title>/<h1>
("… Online Latino HD"), then applied to every embed on the page.

Emits the same pydantic models as the repelisplus scraper so the API response
schema — and therefore the frontend — is byte-identical.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.cache.factory import get_cache
from app.extractors import cf_proxy
from app.logging_config import get_logger

from app.extractors.repelisplus.client import http_get
from app.extractors.repelisplus.embeds import (
    RepelisplusEmbed,
    RepelisplusEmbedsResponse,
    _audio_priority,
)

from .discover import PELISPLUSHD_BASE

log = get_logger(__name__)

_EMBED_TTL_S = 10 * 60

# Attribute order is not guaranteed, so match lid/url independently within
# the same <span> rather than assuming `lid` precedes `url`.
_SPAN_RE = re.compile(r"<span\b([^>]*\blid=[^>]*)>", re.IGNORECASE)
_ATTR_LID_RE = re.compile(r'\blid="(\d+)"', re.IGNORECASE)
_ATTR_URL_RE = re.compile(r'\burl="([^"]+)"', re.IGNORECASE)
_TAB_RE = re.compile(
    r'<li[^>]*\bdata-id="(\d+)"[^>]*>\s*<a[^>]*>([^<]{1,60})</a>',
    re.IGNORECASE | re.DOTALL,
)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# MOVIE pages use a different shape than episode pages: no `#link_url` block
# and no tab list at all — each player is a `data-url="https://…"` attribute.
# Verified 2026-07-22 on /pelicula/matrix, which exposes streamwish / vidhidepro
# / voe / waaw this way. Parsed as a fallback when the span form yields nothing.
_DATA_URL_RE = re.compile(r'\bdata-url="(https?://[^"]+)"', re.IGNORECASE)


def _detect_page_audio(html: str) -> str | None:
    """Audio track for the whole page, from <title>. pelisplushd publishes a
    separate page per dub, so one value covers every embed on it."""
    m = _TITLE_RE.search(html)
    hay = (m.group(1) if m else html[:4000]).lower()
    if "latino" in hay:
        return "latino"
    if "castellano" in hay or "españa" in hay:
        return "castellano"
    if "subtitulad" in hay or "vose" in hay or "sub " in hay:
        return "subtitulado"
    if "ingl" in hay or "english" in hay:
        return "english"
    return None


def _classify_server(url: str) -> str:
    """Normalized provider key. Extends the repelisplus host table with the
    hosts pelisplushd actually serves (pelistop/SBFast, uqload)."""
    host = (urlsplit(url).hostname or "").lower()
    for key in (
        "streamwish",
        "doodstream",
        "dood",
        "filemoon",
        "vidhide",
        "voe",
        "uqload",
        "pelistop",
        "streamtape",
        "waaw",
        "netu",
        "nupload",
        "mixdrop",
        "vidguard",
    ):
        if key in host:
            return key
    return host.split(".")[0] if host else "unknown"


async def fetch_embeds(
    page_url: str, *, bypass_cache: bool = False
) -> RepelisplusEmbedsResponse:
    cache = get_cache()
    key = f"pelisplushd:embeds:{page_url}"
    if not bypass_cache:
        cached = await cache.get(key)
        if cached:
            try:
                return RepelisplusEmbedsResponse.model_validate(cached)
            except Exception:
                log.warning("pelisplushd_embeds_cache_invalid", page=page_url)

    r = await http_get(page_url, referer=f"{PELISPLUSHD_BASE}/")
    if r.status_code != 200:
        raise RuntimeError(
            f"pelisplushd_embeds_fetch_failed: {page_url} status={r.status_code}"
        )

    labels: dict[str, str] = {
        m.group(1): m.group(2).strip() for m in _TAB_RE.finditer(r.text)
    }
    page_audio = _detect_page_audio(r.text)

    embeds: list[RepelisplusEmbed] = []
    seen: set[str] = set()
    filtered_count = 0
    for sm in _SPAN_RE.finditer(r.text):
        attrs = sm.group(1)
        lid_m, url_m = _ATTR_LID_RE.search(attrs), _ATTR_URL_RE.search(attrs)
        if not lid_m or not url_m:
            continue
        lid, url = lid_m.group(1), url_m.group(1).strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        seen.add(url)
        server = _classify_server(url)
        # Same netu/waaw drop as repelisplus — those route to cfglobalcdn,
        # which blocks even our CF Worker. See cf_proxy.DEAD_NETU_HOSTS.
        if cf_proxy.is_dead_provider(url, server):
            filtered_count += 1
            continue
        label = labels.get(lid) or server
        embeds.append(
            RepelisplusEmbed(
                server=server,
                url=url,
                audio=page_audio,
                label=label or None,
            )
        )

    # Movie-page fallback (see _DATA_URL_RE). Only runs when the episode-style
    # markup produced nothing, so an episode page can never pick up stray
    # data-url attributes from unrelated widgets.
    if not embeds:
        for um in _DATA_URL_RE.finditer(r.text):
            url = um.group(1).strip()
            if url in seen:
                continue
            seen.add(url)
            server = _classify_server(url)
            if cf_proxy.is_dead_provider(url, server):
                filtered_count += 1
                continue
            embeds.append(
                RepelisplusEmbed(
                    server=server,
                    url=url,
                    audio=page_audio,
                    label=server,
                )
            )

    # Audio is uniform per page, so this sort is a no-op today. Kept so the
    # ordering contract matches repelisplus if the site ever mixes dubs.
    embeds.sort(key=lambda e: _audio_priority(e.audio))

    resp = RepelisplusEmbedsResponse(
        embeds=embeds,
        recommended_url=(embeds[0].url if embeds else None),
        iframe_url=page_url,
    )
    log.info(
        "pelisplushd_embeds_ok",
        page=page_url[:100],
        count=len(embeds),
        filtered_dead=filtered_count,
        audio=page_audio,
        labels=[e.label for e in embeds],
    )
    await cache.set(key, resp.model_dump(mode="json"), ttl=_EMBED_TTL_S)
    return resp
