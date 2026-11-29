"""Scrape repelisplus's `<li data-server="b64"><span>label</span></li>` tabs
via curl_cffi (CF cookie from client.py). No patchright."""

from __future__ import annotations

import base64
import re

from app.cache.factory import get_cache
from app.extractors import cf_proxy
from app.logging_config import get_logger
from pydantic import BaseModel

from .client import http_get
from .discover import REPELISPLUS_BASE

log = get_logger(__name__)


class RepelisplusEmbed(BaseModel):
    server: str  # nupload | waaw | ...
    url: str  # decoded data-server (wrapper URL — pass to extractor as-is)
    quality: str | None = None
    audio: str | None = None  # latino | castellano | subtitulado | english
    label: str | None = None  # raw `Opción 1 · Latino` etc.


class RepelisplusEmbedsResponse(BaseModel):
    embeds: list[RepelisplusEmbed]
    recommended_url: str | None = None
    iframe_url: str


_LI_RE = re.compile(
    r'<li[^>]*data-server="([^"]+)"[^>]*>(.*?)</li>', re.DOTALL
)
_SPAN_RE = re.compile(r"<span[^>]*>([^<]+)</span>")
_EMBED_TTL_S = 10 * 60


def _detect_audio(label: str) -> str | None:
    lo = label.lower()
    if "latino" in lo or "latín" in lo or "latín" in lo:
        return "latino"
    if "castellano" in lo or "españa" in lo:
        return "castellano"
    if "subt" in lo or "vose" in lo:
        return "subtitulado"
    if "english" in lo or "inglés" in lo or "ingles" in lo:
        return "english"
    return None


def _audio_priority(audio: str | None) -> int:
    return {"latino": 0, "castellano": 1, "subtitulado": 2, "english": 3}.get(
        audio or "", 4
    )


def _classify_server(url: str) -> str:
    from urllib.parse import parse_qs, urlsplit

    host = (urlsplit(url).hostname or "").lower()
    if "nupload" in host and "/iframe" in url:
        # Look at the wrapped inner URL for accurate provider label.
        try:
            inner = parse_qs(urlsplit(url).query).get("url", [None])[0] or ""
            ih = (urlsplit(inner).hostname or "").lower()
            for key in ("waaw", "streamwish", "doodstream", "dood", "filemoon", "vidhide", "voe"):
                if key in ih:
                    return key
        except Exception:
            pass
        return "nupload"
    for key in ("waaw", "streamwish", "doodstream", "dood", "filemoon", "vidhide", "voe", "nupload"):
        if key in host:
            return key
    return host.split(".")[0] if host else "unknown"


def _decode_b64(b64: str) -> str | None:
    s = b64.strip() + "=" * (-len(b64.strip()) % 4)
    for fn in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            text = fn(s).decode("utf-8", errors="strict")
            if text.startswith(("http://", "https://")):
                return text
        except (ValueError, UnicodeDecodeError):
            continue
    return None


async def fetch_embeds(
    page_url: str, *, bypass_cache: bool = False
) -> RepelisplusEmbedsResponse:
    cache = get_cache()
    key = f"repelisplus:embeds:{page_url}"
    if not bypass_cache:
        cached = await cache.get(key)
        if cached:
            try:
                return RepelisplusEmbedsResponse.model_validate(cached)
            except Exception:
                log.warning("repelisplus_embeds_cache_invalid", page=page_url)

    r = await http_get(page_url, referer=f"{REPELISPLUS_BASE}/")
    if r.status_code != 200:
        raise RuntimeError(
            f"repelisplus_embeds_fetch_failed: {page_url} status={r.status_code}"
        )

    embeds: list[RepelisplusEmbed] = []
    seen: set[str] = set()
    filtered_count = 0
    for m in _LI_RE.finditer(r.text):
        b64, inner = m.group(1), m.group(2)
        decoded = _decode_b64(b64)
        if not decoded or decoded in seen:
            continue
        seen.add(decoded)
        server = _classify_server(decoded)
        # Drop netu/waaw-routed embeds at the source — they go to
        # cfglobalcdn which netu's origin firewall blocks even from
        # the CF Worker. See extractors/cf_proxy.py:DEAD_NETU_HOSTS.
        if cf_proxy.is_dead_provider(decoded, server):
            filtered_count += 1
            continue
        spans = _SPAN_RE.findall(inner)
        label = spans[0].strip() if spans else ""
        embeds.append(
            RepelisplusEmbed(
                server=server,
                url=decoded,
                audio=_detect_audio(label),
                label=label or None,
            )
        )
    embeds.sort(key=lambda e: _audio_priority(e.audio))

    resp = RepelisplusEmbedsResponse(
        embeds=embeds,
        recommended_url=(embeds[0].url if embeds else None),
        iframe_url=page_url,
    )
    log.info(
        "repelisplus_embeds_ok",
        page=page_url[:100],
        count=len(embeds),
        filtered_netu=filtered_count,
        labels=[e.label for e in embeds],
    )
    await cache.set(key, resp.model_dump(mode="json"), ttl=_EMBED_TTL_S)
    return resp
