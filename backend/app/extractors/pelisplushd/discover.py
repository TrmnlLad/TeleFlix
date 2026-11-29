"""Title → canonical pelisplushd URL.

Replaces the repelisplus discovery layer. repelisplus.buzz's `?s=` search
stopped filtering entirely — every query returned the same handful of
unrelated slugs (`ted`, `teddy-la-magia-de-la-navidad`, `barbie-y-chelsea`…),
so `_score` never cleared the 0.4 threshold and every title 404'd with
`repelisplus: no match`. Verified 2026-07-22: searching "matrix",
"la familia peluche" and a nonsense string all returned the same 5-6 results.

pelisplushd.la's `/search?s=` genuinely filters (matrix → 5 matrix titles,
nonsense → 0 results), and its URL scheme is fully deterministic:

    series page   https://www.pelisplushd.la/serie/{slug}
    episode page  https://www.pelisplushd.la/serie/{slug}/temporada/{S}/capitulo/{E}
    movie page    https://www.pelisplushd.la/pelicula/{slug}

Everything downstream (wrapper descent, browser capture, segment validation)
is provider-agnostic and unchanged — it operates on the uqload/dood/pelistop
URLs this site yields, exactly as it did for repelisplus.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Literal
from urllib.parse import quote_plus

from app.cache.factory import get_cache
from app.logging_config import get_logger

from app.extractors.repelisplus.client import http_get

log = get_logger(__name__)

PELISPLUSHD_BASE = "https://www.pelisplushd.la"

# Slugs are stable post-publish; cache 30 days.
_DISCOVER_TTL_S = 30 * 24 * 3600
_STOP_WORDS = {"de", "la", "el", "los", "las", "y", "en", "al", "un", "una"}

# Result links on /search?s= — both absolute and root-relative forms appear.
_RESULT_LINK_RE = re.compile(
    r'href="(?:' + re.escape(PELISPLUSHD_BASE) + r')?/(serie|pelicula)/([^/"?#]+)/?"',
    re.IGNORECASE,
)

ContentType = Literal["movie", "series"]


def _slug_words(slug: str) -> set[str]:
    return {w for w in slug.lower().split("-") if w} - _STOP_WORDS


def _query_words(query: str) -> set[str]:
    # Keep digits: sequels/years ("matrix 2") are meaningful discriminators.
    # Accented chars are folded by the slug side, so match both forms.
    return {
        w for w in re.findall(r"[a-z0-9áéíóúñü]+", query.lower()) if w not in _STOP_WORDS
    }


def _fold(words: set[str]) -> set[str]:
    """Strip accents so 'peluche'/'péluche' and 'accion'/'acción' unify."""
    table = str.maketrans("áéíóúñü", "aeiounu")
    return {w.translate(table) for w in words}


def _compact(s: str) -> str:
    """Lowercase, accent-folded, alphanumerics only — no spaces/punctuation."""
    table = str.maketrans("áéíóúñü", "aeiounu")
    return re.sub(r"[^a-z0-9]+", "", s.lower().translate(table))


# Character-similarity floor. Below this the char path contributes nothing, so
# a merely-same-prefix title ("La familia del futuro") can't outrank the real
# match. 0.82 accepts the one-character gap in pluche/peluche while rejecting
# the unrelated candidates observed in search results.
_CHAR_SIM_FLOOR = 0.82


def _score(slug: str, query: str) -> float:
    """max(token overlap, whole-string similarity).

    Token overlap alone is not enough. TMDB's canonical title for this show is
    "La familia P. Luche", but the site indexes it as "la-familia-peluche" —
    the name is a pun ("P. Luche" ≈ "peluche"). Tokenized, the query yields
    {familia, p, luche} against {familia, peluche}: one shared word, score
    0.283, below the 0.4 gate. No mechanical token transform bridges that
    (merging p+luche gives "pluche", not "peluche").

    Compacted to "lafamiliapluche" vs "lafamiliapeluche" the two differ by a
    single character — SequenceMatcher rates them ~0.97. So the char path
    catches punctuation, spacing, and small spelling drift that tokens miss,
    while the token path still handles word-order and subset matches.
    """
    sw, qw = _fold(_slug_words(slug)), _fold(_query_words(query))
    token = 0.0
    if sw and qw:
        inter = len(sw & qw)
        coverage = inter / max(len(qw), 1)
        jaccard = inter / len(sw | qw)
        token = jaccard * 0.6 + coverage * 0.4

    cs, cq = _compact(slug), _compact(query)
    char = 0.0
    if cs and cq:
        ratio = SequenceMatcher(None, cs, cq).ratio()
        if ratio >= _CHAR_SIM_FLOOR:
            char = ratio
    return max(token, char)


def _query_variants(title: str) -> list[str]:
    """Search queries to try, in order, until one returns results.

    The site's search is a literal match — it returned 0 results for
    "La familia P. Luche" while "La familia Peluche" returned the show. So
    when the exact title finds nothing we progressively relax the query and
    let the RANKER (which always scores against the original title) pick the
    right row from a broader result set.
    """
    variants: list[str] = [title]
    # Punctuation stripped: "Marvel's Agents of S.H.I.E.L.D." → "Marvels Agents of SHIELD"
    depunct = re.sub(r"[^\w\s]", "", title).strip()
    if depunct and depunct != title:
        variants.append(depunct)
    # Progressively drop trailing words, down to two, so a distinctive prefix
    # still finds the row ("La familia P. Luche" → "La familia").
    words = [w for w in re.split(r"\s+", depunct or title) if w]
    for n in range(len(words) - 1, 1, -1):
        variants.append(" ".join(words[:n]))
    # De-dupe, preserve order.
    seen: set[str] = set()
    return [v for v in variants if not (v.lower() in seen or seen.add(v.lower()))]


def _cache_key(title: str, content_type: ContentType) -> str:
    return f"pelisplushd:discover:{content_type}:{title.lower().strip()}"


def episode_url_for(series_page_url: str, season: int, episode: int) -> str | None:
    """`/serie/{slug}` + S/E → `/serie/{slug}/temporada/{S}/capitulo/{E}`.

    Note the path shape differs from repelisplus (`/episodio/{slug}-{S}x{E}/`),
    which is why this is a per-provider function rather than shared.
    """
    m = re.search(r"/serie/([^/?#]+)", series_page_url)
    if not m:
        return None
    slug = m.group(1).rstrip("/")
    return f"{PELISPLUSHD_BASE}/serie/{slug}/temporada/{int(season)}/capitulo/{int(episode)}"


async def discover_url(
    title: str,
    content_type: ContentType,
    *,
    bypass_cache: bool = False,
) -> str | None:
    """Find `https://www.pelisplushd.la/{serie|pelicula}/{slug}` for `title`."""
    cache = get_cache()
    key = _cache_key(title, content_type)
    if not bypass_cache:
        cached = await cache.get(key)
        if cached:
            return str(cached)

    target_kind = "serie" if content_type == "series" else "pelicula"

    # Accumulate across variants: a relaxed query can surface the right row
    # that the exact title missed. Ranking always uses the ORIGINAL title, so
    # broadening the search never loosens the match quality bar.
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    tried: list[str] = []
    for variant in _query_variants(title):
        tried.append(variant)
        r = await http_get(
            f"{PELISPLUSHD_BASE}/search?s={quote_plus(variant)}",
            referer=f"{PELISPLUSHD_BASE}/",
        )
        if r.status_code != 200:
            log.warning(
                "pelisplushd_discover_search_status",
                status=r.status_code,
                title=title,
                variant=variant,
            )
            continue
        for hm in _RESULT_LINK_RE.finditer(r.text):
            kind, slug = hm.group(1).lower(), hm.group(2).rstrip("/")
            if kind != target_kind or slug in seen:
                continue
            seen.add(slug)
            candidates.append((slug, f"{PELISPLUSHD_BASE}/{kind}/{slug}"))
        # Stop as soon as a variant produced a confident match — no need to
        # keep broadening (and hammering the site) once we have a winner.
        if candidates and max(_score(s, title) for s, _ in candidates) >= 0.4:
            break

    if not candidates:
        log.warning(
            "pelisplushd_discover_no_results",
            title=title,
            kind=target_kind,
            variants_tried=tried,
        )
        return None

    ranked = sorted(
        ((s, u, _score(s, title)) for s, u in candidates),
        key=lambda x: x[2],
        reverse=True,
    )
    best_slug, best_url, best_score = ranked[0]
    if best_score < 0.4:
        log.warning(
            "pelisplushd_discover_weak",
            title=title,
            best=best_slug,
            score=round(best_score, 3),
            considered=len(candidates),
        )
        return None
    await cache.set(key, best_url, ttl=_DISCOVER_TTL_S)
    log.info(
        "pelisplushd_discover_ok",
        title=title,
        best=best_slug,
        score=round(best_score, 3),
        considered=len(candidates),
    )
    return best_url
