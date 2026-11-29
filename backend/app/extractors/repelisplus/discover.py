"""Title → canonical repelisplus URL via curl_cffi (no patchright)."""

from __future__ import annotations

import re
from typing import Literal

from app.cache.factory import get_cache
from app.logging_config import get_logger

from .client import http_get

log = get_logger(__name__)

REPELISPLUS_BASE = "https://repelisplus.buzz"

# Slugs are stable post-publish; cache 30 days.
_DISCOVER_TTL_S = 30 * 24 * 3600
# 4-char random suffix repelisplus appends (e.g. `-ztui`); strip
# before slug-word matching so it doesn't dilute the score.
_SUFFIX_RE = re.compile(r"-[a-z]{4}$")
_STOP_WORDS = {"de", "la", "el", "los", "las", "y", "en", "al", "un", "una"}
_RESULT_LINK_RE = re.compile(
    r'href="(?:'
    + re.escape(REPELISPLUS_BASE)
    + r')?(/(serie|pelicula)/([^/"]+)/?)"',
    re.IGNORECASE,
)

ContentType = Literal["movie", "series"]


def _slug_words(slug: str) -> set[str]:
    return {w for w in _SUFFIX_RE.sub("", slug.lower()).split("-") if w} - _STOP_WORDS


def _query_words(query: str) -> set[str]:
    return {
        w for w in re.findall(r"[a-záéíóúñ]+", query.lower())
        if w not in _STOP_WORDS
    }


def _score(slug: str, query: str) -> float:
    sw, qw = _slug_words(slug), _query_words(query)
    if not sw or not qw:
        return 0.0
    inter = len(sw & qw)
    coverage = inter / max(len(qw), 1)
    jaccard = inter / len(sw | qw)
    return jaccard * 0.6 + coverage * 0.4


def _cache_key(title: str, content_type: ContentType) -> str:
    return f"repelisplus:discover:{content_type}:{title.lower().strip()}"


def episode_url_for(series_page_url: str, season: int, episode: int) -> str | None:
    m = re.search(r"/serie/([^/?#]+)/?", series_page_url)
    if not m:
        return None
    slug = m.group(1).rstrip("/")
    return f"{REPELISPLUS_BASE}/episodio/{slug}-{season}x{episode}/"


async def discover_url(
    title: str,
    content_type: ContentType,
    *,
    bypass_cache: bool = False,
) -> str | None:
    """Find `https://repelisplus.buzz/{serie|pelicula}/{slug}/` for `title`."""
    cache = get_cache()
    key = _cache_key(title, content_type)
    if not bypass_cache:
        cached = await cache.get(key)
        if cached:
            return str(cached)

    target_kind = "serie" if content_type == "series" else "pelicula"
    search_url = f"{REPELISPLUS_BASE}/?s=" + title.replace(" ", "+")
    r = await http_get(search_url, referer=f"{REPELISPLUS_BASE}/")
    if r.status_code != 200:
        log.warning("repelisplus_discover_search_status", status=r.status_code, title=title)
        return None

    # Exact match → WP redirects to canonical /serie/{slug}/.
    final = str(getattr(r, "url", search_url)).split("?", 1)[0].rstrip("/")
    m = re.match(
        r"^" + re.escape(REPELISPLUS_BASE) + r"/(serie|pelicula)/([^/]+)$",
        final,
    )
    if m and m.group(1) == target_kind:
        url = final + "/"
        await cache.set(key, url, ttl=_DISCOVER_TTL_S)
        log.info("repelisplus_discover_exact", title=title, url=url)
        return url

    # Otherwise scrape the results page.
    candidates: list[tuple[str, str]] = []
    for hm in _RESULT_LINK_RE.finditer(r.text):
        path = hm.group(1).rstrip("/") + "/"
        if hm.group(2).lower() == target_kind:
            candidates.append((hm.group(3).rstrip("/"), REPELISPLUS_BASE + path))
    if not candidates:
        log.warning("repelisplus_discover_no_results", title=title, kind=target_kind)
        return None

    ranked = sorted(
        ((s, u, _score(s, title)) for s, u in candidates),
        key=lambda x: x[2],
        reverse=True,
    )
    best_slug, best_url, best_score = ranked[0]
    if best_score < 0.4:
        log.warning(
            "repelisplus_discover_weak", title=title, best=best_slug,
            score=round(best_score, 3),
        )
        return None
    await cache.set(key, best_url, ttl=_DISCOVER_TTL_S)
    log.info(
        "repelisplus_discover_ok",
        title=title, best=best_slug, score=round(best_score, 3),
        considered=len(candidates),
    )
    return best_url
