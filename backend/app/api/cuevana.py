"""Cuevana3 (Spanish VOD) integration — discovery + iframe playback.

MVP scope (2026-05-19): wraps the cuevana3.sc public REST namespace at
`/wp-json/cuevana/v1/*` and exposes normalized JSON to our frontend.
Playback is iframe-based for now (we iframe the cuevana3.sc page URL,
same as the VidFast Pro iframe fallback path) — provider extraction
(streamwish/voe/doodstream/etc. → direct m3u8) is a follow-up.

Why thin-wrapper vs reusing cuevana's shapes directly: insulates the
frontend from cuevana-specific schema churn (their `info` field carries
some funky nested arrays for genres, etc.) and lets us swap the
underlying provider out later without front-end changes.

All cuevana endpoints we touch are open-CORS, no auth required, no
rate limit observed. We cache responses briefly to be polite + because
LiteSpeed in front of them caches edge-side anyway.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.api.cuevana_stream_proxy import probe_progressive, remember_cuevana_stream
from app.cache.factory import get_cache
from app.extractors import cf_proxy
from app.extractors.cuevana import (
    DEFAULT_UA as EXTRACTOR_UA,
    ExtractorError,
    extract_with_failover,
)
from app.extractors.repelisplus import extract_repelisplus
from app.logging_config import get_logger

router = APIRouter(prefix="/cuevana", tags=["cuevana"])
log = get_logger(__name__)

CUEVANA_BASE = "https://cuevana3.sc"
CUEVANA_API = f"{CUEVANA_BASE}/wp-json/cuevana/v1"
TMDB_IMG_BASE = "https://image.tmdb.org/t/p"

# Realistic browser UA — cuevana3 doesn't currently filter by UA but
# their LiteSpeed/Cloudflare layers occasionally do, cheap insurance.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Encoding": "gzip",
    "Referer": f"{CUEVANA_BASE}/",
}

# Cache TTLs. Catalog browse changes when new releases drop (a few times
# a day); search results similar. Episodes list is stable per series until
# new episodes ship. Embed URLs we DON'T cache — the underlying provider
# tokens behind them rotate.
_TTL_SEARCH_S = 60
_TTL_LISTING_S = 600
_TTL_EPISODES_S = 6 * 3600
_TTL_TITLE_S = 6 * 3600


# --- Normalized response models ----------------------------------------

class CuevanaGenre(BaseModel):
    name: str
    slug: str | None = None


class CuevanaItem(BaseModel):
    """One title (movie or series) in any list response."""

    post_id: int = Field(description="cuevana3 post identifier — used in subsequent calls.")
    title: str
    type: Literal["movie", "series"]
    cuevana_path: str = Field(description="Path on cuevana3.sc (no host) — used for iframe playback.")
    poster_url: str | None = None
    release: str | None = None
    rating: float | None = None
    genres: list[CuevanaGenre] = []


class CuevanaSearchResponse(BaseModel):
    items: list[CuevanaItem]


class CuevanaListResponse(BaseModel):
    items: list[CuevanaItem]
    page: int
    total_pages: int
    total_items: int


class CuevanaEpisode(BaseModel):
    season_number: int
    episode_number: int
    name: str
    overview: str | None = None
    runtime_minutes: int | None = None
    still_url: str | None = None
    slug: str = Field(description="Episode URL slug on cuevana3 — used for per-episode iframe playback.")


class CuevanaEpisodesResponse(BaseModel):
    series_post_id: int
    total_episodes: int
    # Outer list indexed by season index (0-based — season 1 is index 0).
    # Inner list is episodes in air order.
    seasons: list[list[CuevanaEpisode]]


class CuevanaEmbed(BaseModel):
    server: str
    url: str
    quality: str | None = None
    audio: str | None = None


class CuevanaEmbedResponse(BaseModel):
    embeds: list[CuevanaEmbed]
    # Best embed URL to iframe by default — first Spanish-audio embed if
    # any, else first English. None only if upstream returned zero embeds.
    recommended_url: str | None = None
    # Full cuevana3.sc URL that frontends can iframe as a last-resort
    # fallback. NOT the default — shows cuevana's full site chrome.
    cuevana_iframe_url: str


class CuevanaResolveResponse(BaseModel):
    """Ad-free playback response — points at our proxy, headers are
    handled server-side. `stream_url` is relative; the frontend
    prepends its API base."""

    stream_url: str = Field(description="Relative URL on our backend — /cuevana/stream/{id}/playlist.m3u8 for HLS or /cuevana/stream/{id}/segment for mp4.")
    kind: Literal["hls", "mp4"]
    provider_used: str = Field(description="Provider whose extractor produced the URL.")
    source: Literal["cuevana", "repelisplus"] = Field(
        default="cuevana",
        description="Which upstream source actually served — cuevana3 by default; repelisplus is the empty-cuevana fallback.",
    )
    upstream_host: str | None = Field(
        default=None,
        description="Hostname of the captured upstream CDN (e.g. playnixes.com) — surfaces the actual source for UI attribution.",
    )
    providers_tried: list[str] = Field(default_factory=list)
    cached: bool = False


# --- Internal HTTP helpers ---------------------------------------------

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            headers=_HEADERS,
            timeout=httpx.Timeout(15.0, connect=8.0),
            follow_redirects=True,
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _get_json(path: str, params: dict[str, Any] | None = None) -> Any:
    """GET a cuevana endpoint, return parsed JSON, raise 502 on failure.

    Caller-side errors (404 from upstream on missing items) bubble up as
    httpx.HTTPStatusError → 502 here; the cleaner per-route handling is
    to catch httpx exceptions at the route boundary.
    """
    client = _get_client()
    try:
        r = await client.get(f"{CUEVANA_API}{path}", params=params)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        log.warning("cuevana_upstream_status", path=path, status=e.response.status_code)
        raise HTTPException(
            status_code=502, detail=f"cuevana upstream returned {e.response.status_code}"
        ) from e
    except httpx.HTTPError as e:
        log.warning("cuevana_upstream_error", path=path, error=str(e))
        raise HTTPException(status_code=502, detail="cuevana upstream unreachable") from e


def _classify_type(cuevana_path: str) -> Literal["movie", "series"]:
    """Cuevana's URL pattern: /peliculas-online/{id}/... vs /series-online/{id}/..."""
    return "series" if "/series-online/" in cuevana_path else "movie"


def _poster_url(cover: str | None) -> str | None:
    """cuevana's `cover` is a TMDB poster path (e.g. /tAbqhMUu5cgr1.jpg).
    Stitch the TMDB image CDN base on for a usable URL."""
    if not cover:
        return None
    if cover.startswith("http"):
        return cover
    return f"{TMDB_IMG_BASE}/w342{cover if cover.startswith('/') else '/' + cover}"


def _still_url(still: str | None) -> str | None:
    if not still:
        return None
    if still.startswith("http"):
        return still
    return f"{TMDB_IMG_BASE}/w300{still if still.startswith('/') else '/' + still}"


def _normalize_item(raw: dict[str, Any]) -> CuevanaItem | None:
    """Normalize a search/list result. Returns None if the shape is too off
    to use (defensive — cuevana occasionally returns items with missing keys
    instead of omitting them)."""
    link = raw.get("link") or ""
    if not link:
        return None
    info = raw.get("info") or {}
    post_id = info.get("_id") or info.get("id")
    if not post_id:
        # Try to lift it out of the link path: /peliculas-online/{id}/{slug}/
        parts = [p for p in link.split("/") if p]
        for p in parts:
            if p.isdigit():
                post_id = int(p)
                break
    if not post_id:
        return None

    rating_raw = info.get("ratingValue")
    try:
        rating = float(rating_raw) if rating_raw not in (None, "") else None
    except (TypeError, ValueError):
        rating = None

    # genres come as list of [name, slug_path, id_int] triples.
    genres: list[CuevanaGenre] = []
    for g in info.get("genres") or []:
        if isinstance(g, list) and g:
            genres.append(CuevanaGenre(name=str(g[0]), slug=str(g[1]) if len(g) > 1 else None))
        elif isinstance(g, dict):
            genres.append(CuevanaGenre(name=str(g.get("name", "")), slug=g.get("slug")))

    return CuevanaItem(
        post_id=int(post_id),
        title=raw.get("title") or "",
        type=_classify_type(link),
        cuevana_path=link,
        poster_url=_poster_url(info.get("cover") or info.get("poster")),
        release=info.get("release") or info.get("year"),
        rating=rating,
        genres=genres,
    )


# --- Public routes ----------------------------------------------------


@router.get(
    "/search",
    operation_id="cuevana_search",
    response_model=CuevanaSearchResponse,
    summary="Search the cuevana3 Spanish catalog",
)
async def cuevana_search(q: str = Query(..., min_length=1, max_length=120)) -> CuevanaSearchResponse:
    cache = get_cache()
    key = f"cuevana:search:{q.lower()}"
    cached = await cache.get(key)
    if cached is not None:
        return CuevanaSearchResponse.model_validate(cached)
    raw = await _get_json("/search", params={"q": q})
    items = [it for r in (raw.get("data") or []) if (it := _normalize_item(r)) is not None]
    resp = CuevanaSearchResponse(items=items)
    await cache.set(key, resp.model_dump(mode="json"), ttl=_TTL_SEARCH_S)
    return resp


@router.get(
    "/trending",
    operation_id="cuevana_trending",
    response_model=CuevanaListResponse,
    summary="Trending Spanish titles (cuevana3 tendencias)",
)
async def cuevana_trending(page: int = Query(1, ge=1, le=50)) -> CuevanaListResponse:
    return await _paginated("/tendencias", page=page, cache_prefix="cuevana:trending")


@router.get(
    "/movies",
    operation_id="cuevana_movies",
    response_model=CuevanaListResponse,
    summary="Browse Spanish movies catalog (cuevana3 moviespage)",
)
async def cuevana_movies(page: int = Query(1, ge=1, le=500)) -> CuevanaListResponse:
    return await _paginated("/moviespage", page=page, cache_prefix="cuevana:movies")


@router.get(
    "/series",
    operation_id="cuevana_series",
    response_model=CuevanaListResponse,
    summary="Browse Spanish series catalog (cuevana3 seriespage)",
)
async def cuevana_series(page: int = Query(1, ge=1, le=500)) -> CuevanaListResponse:
    return await _paginated("/seriespage", page=page, cache_prefix="cuevana:series")


async def _paginated(
    cuevana_path: str, *, page: int, cache_prefix: str
) -> CuevanaListResponse:
    cache = get_cache()
    key = f"{cache_prefix}:{page}"
    cached = await cache.get(key)
    if cached is not None:
        return CuevanaListResponse.model_validate(cached)
    raw = await _get_json(cuevana_path, params={"page": page})
    items = [
        it for r in (raw.get("data") or []) if (it := _normalize_item(r)) is not None
    ]
    resp = CuevanaListResponse(
        items=items,
        page=page,
        total_pages=int(raw.get("total_pages") or 1),
        total_items=int(raw.get("total_posts") or len(items)),
    )
    await cache.set(key, resp.model_dump(mode="json"), ttl=_TTL_LISTING_S)
    return resp


@router.get(
    "/title/{post_id}/episodes",
    operation_id="cuevana_episodes",
    response_model=CuevanaEpisodesResponse,
    summary="Episode list for a series (numbered by snum/enum)",
)
async def cuevana_episodes(post_id: int) -> CuevanaEpisodesResponse:
    cache = get_cache()
    key = f"cuevana:episodes:{post_id}"
    cached = await cache.get(key)
    if cached is not None:
        return CuevanaEpisodesResponse.model_validate(cached)
    raw = await _get_json(f"/episodes/{post_id}")
    data = raw.get("data") or []
    seasons: list[list[CuevanaEpisode]] = []
    for season in data:
        season_eps: list[CuevanaEpisode] = []
        for ep in season or []:
            try:
                season_eps.append(
                    CuevanaEpisode(
                        season_number=int(ep.get("snum") or 0),
                        episode_number=int(ep.get("enum") or 0),
                        name=str(ep.get("name") or "Untitled"),
                        overview=ep.get("overview") or None,
                        runtime_minutes=int(ep["runtime"]) if ep.get("runtime") else None,
                        still_url=_still_url(ep.get("still_path")),
                        slug=str(ep.get("slug") or ""),
                    )
                )
            except (ValueError, TypeError):
                # Skip malformed episodes rather than 500 the whole list
                continue
        seasons.append(season_eps)
    resp = CuevanaEpisodesResponse(
        series_post_id=post_id,
        total_episodes=int(raw.get("total_episodes") or sum(len(s) for s in seasons)),
        seasons=seasons,
    )
    await cache.set(key, resp.model_dump(mode="json"), ttl=_TTL_EPISODES_S)
    return resp


def _build_embeds(
    embeds_raw: list[Any], lang: str | None
) -> tuple[list[CuevanaEmbed], str | None]:
    """Normalize + sort upstream embeds. Returns (list, recommended_url).

    Filters out netu-routed embeds (waaw.tv / waaw.to / netu.tv) at
    the source — neither our backend nor the CF Worker can reach
    netu's origin (allowlisted to residential IPs only). Showing
    these as chips would lead the user to a broken player.
    """
    embeds: list[CuevanaEmbed] = []
    for e in embeds_raw:
        try:
            audio = (e.get("audio") or "").lower()
            if lang and lang.lower() not in audio:
                continue
            url = str(e.get("url") or "")
            if not url:
                continue
            server = str(e.get("server") or e.get("service_name") or "unknown")
            # Skip dead-end netu/waaw chains entirely — see
            # extractors/cf_proxy.py:DEAD_NETU_HOSTS for rationale.
            if cf_proxy.is_dead_provider(url, server):
                continue
            embeds.append(
                CuevanaEmbed(
                    server=server,
                    url=url,
                    quality=e.get("quality"),
                    audio=e.get("audio"),
                )
            )
        except (ValueError, TypeError):
            continue

    def _audio_rank(emb: CuevanaEmbed) -> int:
        a = (emb.audio or "").lower()
        if "spanish" in a or "latin" in a or "español" in a or "espanol" in a:
            return 0
        return 1

    embeds.sort(key=_audio_rank)
    return embeds, (embeds[0].url if embeds else None)


@router.get(
    "/title/{post_id}/embed",
    operation_id="cuevana_embed",
    response_model=CuevanaEmbedResponse,
    summary="Movie player embeds (use the per-episode endpoint for series)",
    description=(
        "Returns provider embed URLs for a MOVIE. For movies cuevana returns "
        "doo.lat/fakeplayer.php wrappers that handle freshness + referer "
        "internally. For SERIES, the /player/{id} endpoint returns stale "
        "S01E01 URLs — callers MUST use /title/{id}/episode/{season}/{episode}/embed "
        "for series playback instead."
    ),
)
async def cuevana_embed(
    post_id: int,
    lang: str | None = Query(None, description="Optional audio filter."),
    path: str | None = Query(None, description="Cuevana path for the title (for fallback URL)."),
) -> CuevanaEmbedResponse:
    raw = await _get_json(f"/player/{post_id}")
    data = raw.get("data") or {}
    embeds, recommended_url = _build_embeds(data.get("embeds") or [], lang)

    if path:
        rel = path if path.startswith("/") else f"/{path}"
        cuevana_iframe_url = f"{CUEVANA_BASE}{rel}"
    else:
        cuevana_iframe_url = CUEVANA_BASE

    return CuevanaEmbedResponse(
        embeds=embeds,
        recommended_url=recommended_url,
        cuevana_iframe_url=cuevana_iframe_url,
    )


@router.get(
    "/title/{post_id}/episode/{season}/{episode}/embed",
    operation_id="cuevana_episode_embed",
    response_model=CuevanaEmbedResponse,
    summary="Per-episode embeds for a series episode (live URLs)",
    description=(
        "Hits cuevana's /episode/{post_id}/{season}/{episode} REST endpoint, "
        "which returns FRESH per-episode provider URLs. The series-level "
        "/player/{id} endpoint returns stale S01E01 URLs (often 404) — this "
        "is the only reliable path for series playback."
    ),
)
async def cuevana_episode_embed(
    post_id: int,
    season: int,
    episode: int,
    lang: str | None = Query(None, description="Optional audio filter."),
    path: str | None = Query(None, description="Cuevana path (for fallback URL)."),
) -> CuevanaEmbedResponse:
    raw = await _get_json(f"/episode/{post_id}/{season}/{episode}")
    data = raw.get("data") or {}
    embeds, recommended_url = _build_embeds(data.get("embeds") or [], lang)

    # Cuevana doesn't expose standalone /ver-el-episodio/ pages —
    # the series landing page's React renders episodes inline via
    # tabs. So the iframe URL for any episode = the series page URL.
    if path:
        rel = path if path.startswith("/") else f"/{path}"
        cuevana_iframe_url = f"{CUEVANA_BASE}{rel}"
    else:
        cuevana_iframe_url = CUEVANA_BASE

    return CuevanaEmbedResponse(
        embeds=embeds,
        recommended_url=recommended_url,
        cuevana_iframe_url=cuevana_iframe_url,
    )


# --- Ad-free resolve --------------------------------------------------

async def _build_resolve_response(
    *,
    stream: Any,
    tried: list[str],
    cache_key: str,
    source: Literal["cuevana", "repelisplus"] = "cuevana",
) -> CuevanaResolveResponse:
    stream_id = await remember_cuevana_stream(
        upstream_url=stream.url,
        referer=stream.referer,
        user_agent=stream.user_agent,
        cookies=stream.cookies,
        playlists_b64=stream.playlists_b64,
    )
    proxy_url = (
        f"/cuevana/stream/{stream_id}/playlist.m3u8"
        if stream.kind == "hls"
        else f"/cuevana/stream/{stream_id}/segment"
    )
    upstream_host: str | None = None
    try:
        from urllib.parse import urlsplit as _urlsplit

        upstream_host = (_urlsplit(stream.url).hostname or None)
    except Exception:
        pass
    resp = CuevanaResolveResponse(
        stream_url=proxy_url,
        kind=stream.kind,
        provider_used=stream.provider,
        source=source,
        upstream_host=upstream_host,
        providers_tried=tried,
    )
    await get_cache().set(cache_key, resp.model_dump(mode="json"), ttl=300)
    return resp


# A resolve can take minutes (browser-based providers, ~60s each), but
# Cloudflare drops a tunnelled request at 100s with a 524, which the
# player showed as "ad-free failed". So each resolve runs as a shared
# background task: a request waits up to RESOLVE_WAIT_S, then gets a 202
# and asks again, joining the SAME task (no duplicate extraction). A
# finished task stays joinable for RESOLVE_KEEP_S so a poll that arrives
# just after completion still gets its error (successes are also cached
# for 5 min by _build_resolve_response); a Retry after that starts fresh.
RESOLVE_WAIT_S = 80.0
RESOLVE_KEEP_S = 10.0
_inflight: dict[str, asyncio.Task[CuevanaResolveResponse]] = {}


def _forget_later(key: str, task: asyncio.Task[CuevanaResolveResponse]) -> None:
    if not task.cancelled():
        task.exception()  # mark retrieved; awaiters still get it re-raised

    def _drop() -> None:
        if _inflight.get(key) is task:
            del _inflight[key]

    asyncio.get_running_loop().call_later(RESOLVE_KEEP_S, _drop)


async def _verify_playable(stream: Any) -> None:
    """Reject an extracted progressive stream the proxy can't fetch, so
    failover moves to the next provider instead of returning a dead link."""
    if stream.kind != "mp4":
        return
    status = await probe_progressive(
        stream.url,
        referer=stream.referer,
        user_agent=stream.user_agent,
        cookies=stream.cookies,
    )
    if status not in (200, 206):
        raise ExtractorError(
            f"{stream.provider}: extracted URL is not playable "
            f"(upstream HTTP {status or 'no response'})"
        )


async def _resolve_from_embeds(
    *, cache_key: str, **kwargs: Any
) -> CuevanaResolveResponse | JSONResponse:
    """Cache hit, else join (or start) the shared resolve task for this key.
    kwargs are _do_resolve's other parameters."""
    cached = await get_cache().get(cache_key)
    if cached:
        try:
            return CuevanaResolveResponse.model_validate({**cached, "cached": True})
        except Exception:
            log.warning("cuevana_resolve_cache_invalid", key=cache_key)

    task = _inflight.get(cache_key)
    if task is None:
        task = asyncio.create_task(_do_resolve(cache_key=cache_key, **kwargs))
        _inflight[cache_key] = task
        task.add_done_callback(lambda t, k=cache_key: _forget_later(k, t))
    try:
        return await asyncio.wait_for(asyncio.shield(task), RESOLVE_WAIT_S)
    except asyncio.TimeoutError:
        return JSONResponse(
            {"pending": True, "detail": "still extracting; request again to keep waiting"},
            status_code=202,
            headers={"Retry-After": "1", "Cache-Control": "no-store"},
        )


async def _do_resolve(
    *,
    raw_embeds: list[dict[str, Any]],
    lang: str | None,
    preferred: str | None,
    path: str | None,
    post_id: int | None,
    cache_key: str,
    content_type: Literal["movie", "series"],
    title: str | None,
    year: int | None,
    season: int | None,
    episode: int | None,
) -> CuevanaResolveResponse:
    """Shared body for the movie + series resolve endpoints.

    Order of operations:
      1. Per-embed failover on cuevana's providers (the fast path
         for the 90%+ of titles where cuevana has uploads).
      2. If cuevana embeds are EMPTY and we have a title, fall back
         to repelisplus — patchright searches their catalog, lands
         on the episode/movie page, decodes their `data-server`
         attrs, navigates to the underlying provider, captures m3u8.
    """
    embeds_sorted, _ = _build_embeds(raw_embeds, lang)
    # vimeos.zip's segments are IP/session-bound and 403 our proxy
    # even with Chrome TLS impersonation. Skip vimeos so failover
    # picks something we can actually serve. Keep vimeos visible in
    # the iframe path elsewhere — only the ad-free extractor cares.
    candidates = [
        (e.server, e.url)
        for e in embeds_sorted
        if "vimeos" not in e.server.lower() and "vimeos" not in e.url.lower()
    ]

    _ = path, post_id  # accepted but currently unused at this layer

    # --- Path A: try cuevana's own providers ---
    #
    # max_attempts=4 (bumped from 2 on 2026-05-29 after episode 1/5 of
    # show 95314 surfaced the gap). Rationale: the old cap meant if the
    # first 2 ordered providers failed (typical: streamwish + filemoon,
    # 22-60s each behind a browser), we gave up — even though doodstream
    # at FAILOVER_ORDER[0] (now-promoted) often serves in ~1s for the
    # same episode. 4 attempts covers doodstream + the JWPlayer-tier
    # trio (streamwish/filemoon/vidhide). Worst-case latency rises from
    # ~120s to ~240s, but the success path is FASTER on average because
    # the new failover order tries the fastest extractor first.
    #
    # The repelisplus fallback is ONLY for cuevana coverage gaps (zero
    # embeds returned, e.g. sitcoms like Family Guy that cuevana lists
    # but never uploaded). When cuevana HAS providers but extraction
    # fails, repelisplus would also fail (same content state) so we
    # don't burn the additional ~30-90s.
    if candidates:
        candidates_sorted = sorted(
            candidates, key=lambda c: 0 if "doo.lat" not in c[1] else 1
        )
        client = _get_client()
        tried: list[str] = []
        try:
            stream, tried = await extract_with_failover(
                candidates_sorted, client, preferred=preferred, max_attempts=4,
                verify=_verify_playable,
            )
            return await _build_resolve_response(
                stream=stream, tried=tried, cache_key=cache_key, source="cuevana"
            )
        except ExtractorError as e:
            log.warning(
                "cuevana_resolve_failed_after_max_tries",
                tried=len(tried),
                tried_providers=tried,
                error=str(e),
            )
            raise HTTPException(
                status_code=502,
                detail=(
                    f"extraction failed after trying {len(tried)} provider(s) — "
                    "content likely DMCA-removed or behind a rotated CDN. "
                    "Use the iframe player instead."
                ),
            ) from e

    # --- Path B: cuevana embed list is EMPTY → try repelisplus ---
    if not title:
        raise HTTPException(
            status_code=404, detail="no embeds available on cuevana"
        )

    log.info(
        "repelisplus_fallback_start",
        title=title,
        content_type=content_type,
        season=season,
        episode=episode,
    )
    try:
        stream = await extract_repelisplus(
            title=title,
            content_type=content_type,
            season=season,
            episode=episode,
            year=year,
        )
    except ExtractorError as e:
        log.warning("repelisplus_fallback_failed", title=title, error=str(e))
        raise HTTPException(
            status_code=502,
            detail=(
                "cuevana has no embeds and the repelisplus fallback also failed: "
                f"{e}"
            ),
        ) from e

    return await _build_resolve_response(
        stream=stream,
        tried=["cuevana(empty)", "repelisplus"],
        cache_key=cache_key,
        source="repelisplus",
    )


@router.get(
    "/title/{post_id}/resolve",
    operation_id="cuevana_resolve",
    response_model=CuevanaResolveResponse,
    summary="Ad-free playback — extracts a direct stream URL for a movie",
)
async def cuevana_resolve(
    post_id: int,
    lang: str | None = Query(None),
    preferred: str | None = Query(None, description="Preferred provider name."),
    path: str | None = Query(
        None,
        description="Cuevana title path (/peliculas-online/...).",
    ),
    title: str | None = Query(
        None,
        description="Movie title — used to search repelisplus.buzz if cuevana has zero embeds.",
    ),
    year: int | None = Query(None, description="Release year (disambiguates repelisplus matches)."),
) -> CuevanaResolveResponse | JSONResponse:
    raw = await _get_json(f"/player/{post_id}")
    data = raw.get("data") or {}
    return await _resolve_from_embeds(
        raw_embeds=data.get("embeds") or [],
        lang=lang,
        preferred=preferred,
        path=path,
        post_id=post_id,
        cache_key=f"cuevana:resolve:m:{post_id}:{lang or ''}:{preferred or ''}",
        content_type="movie",
        title=title,
        year=year,
        season=None,
        episode=None,
    )


@router.get(
    "/title/{post_id}/episode/{season}/{episode}/resolve",
    operation_id="cuevana_episode_resolve",
    response_model=CuevanaResolveResponse,
    summary="Ad-free playback — extracts a direct stream URL for a series episode",
)
async def cuevana_episode_resolve(
    post_id: int,
    season: int,
    episode: int,
    lang: str | None = Query(None),
    preferred: str | None = Query(None),
    path: str | None = Query(None),
    title: str | None = Query(
        None,
        description="Series title — used to search repelisplus.buzz if cuevana returns empty embeds for this episode.",
    ),
    year: int | None = Query(None),
) -> CuevanaResolveResponse | JSONResponse:
    raw = await _get_json(f"/episode/{post_id}/{season}/{episode}")
    data = raw.get("data") or {}
    return await _resolve_from_embeds(
        raw_embeds=data.get("embeds") or [],
        lang=lang,
        preferred=preferred,
        path=path,
        post_id=post_id,
        cache_key=f"cuevana:resolve:s:{post_id}:{season}:{episode}:{lang or ''}:{preferred or ''}",
        content_type="series",
        title=title,
        year=year,
        season=season,
        episode=episode,
    )
