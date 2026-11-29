"""Repelisplus second-source API.

When cuevana3 has no providers for a title (sitcoms like Family Guy,
Simpsons, etc.), the frontend falls back to these endpoints to render
the same iframe-player UX it gets from cuevana, plus ad-free.

Endpoint shapes mirror /cuevana/* so the frontend's existing
provider-chip + AdFreePlayer components work via duck-typed data.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.api.cuevana_stream_proxy import remember_cuevana_stream
from app.extractors.repelisplus import (
    RepelisplusEmbedsResponse,
    extract_repelisplus,
)

# Second source swapped repelisplus.buzz → pelisplushd.la (2026-07-22).
#
# repelisplus.buzz's `?s=` search stopped filtering: every query returned the
# same 5-6 unrelated slugs, so discovery scored 0.0 and EVERY title 404'd with
# "no match". Verified by searching "matrix", "la familia peluche" and a
# nonsense string — identical results for all three, and direct slug probes
# (/serie/la-familia-p-luche etc.) all 404'd too.
#
# pelisplushd.la searches correctly (matrix → 5 matrix titles, nonsense → 0)
# and has a deterministic URL scheme. Only discovery + embed parsing differ;
# the extraction pipeline is shared and unchanged.
#
# Route paths stay /repelisplus/* on purpose so the frontend's provider-chip
# and AdFreePlayer components keep working untouched. The response models are
# the same classes, so the OpenAPI schema is unchanged too.
from app.extractors.pelisplushd import (
    PelisplushdEpisodesResponse,
    discover_url,
    episode_url_for,
    fetch_embeds,
    fetch_episodes,
    resolve_pelisplushd,
)

_SOURCE = "pelisplushd"
from app.extractors.cuevana.base import ExtractorError
from app.logging_config import get_logger

router = APIRouter(prefix="/repelisplus", tags=["repelisplus"])
log = get_logger(__name__)

ContentType = Literal["movie", "series"]


class RepelisplusResolveResponse(BaseModel):
    """Same shape as CuevanaResolveResponse for drop-in playback."""

    stream_url: str
    kind: Literal["hls", "mp4"]
    provider_used: str = "repelisplus"
    source: Literal["repelisplus"] = "repelisplus"
    upstream_host: str | None = None
    providers_tried: list[str] = []
    cached: bool = False


@router.get(
    "/embed",
    operation_id="repelisplus_embed",
    response_model=RepelisplusEmbedsResponse,
    summary="Iframe-player embeds from repelisplus (cuevana fallback)",
)
async def repelisplus_embed(
    title: str = Query(..., min_length=1),
    content_type: ContentType = Query(..., alias="type"),
    season: int | None = Query(None, ge=1),
    episode: int | None = Query(None, ge=1),
) -> RepelisplusEmbedsResponse:
    if content_type == "series" and (season is None or episode is None):
        raise HTTPException(
            status_code=400, detail="series requires season + episode"
        )
    base_page = await discover_url(title, content_type)
    if not base_page:
        raise HTTPException(
            status_code=404,
            detail=f"{_SOURCE}: no match for {title!r}",
        )
    target = (
        episode_url_for(base_page, int(season or 1), int(episode or 1))
        if content_type == "series"
        else base_page
    )
    if not target:
        raise HTTPException(
            status_code=500,
            detail=f"{_SOURCE}: couldn't derive target URL from {base_page}",
        )
    try:
        return await fetch_embeds(target)
    except Exception as e:
        log.warning("second_source_embed_failed", source=_SOURCE, title=title, error=str(e))
        raise HTTPException(
            status_code=502, detail=f"{_SOURCE} embed failed: {e}"
        ) from e


@router.get(
    "/episodes",
    operation_id="repelisplus_episodes",
    response_model=PelisplushdEpisodesResponse,
    summary="Complete season/episode index for a series (cuevana alternative)",
)
async def repelisplus_episodes(
    title: str = Query(..., min_length=1),
    year: int | None = Query(None),
) -> PelisplushdEpisodesResponse:
    """Alternative episode index for a series.

    cuevana3's index is incomplete for some shows — "La familia P. Luche"
    lists 11 episodes with large gaps there vs 81 complete here. The frontend
    exposes both and lets the user choose, rather than silently picking one.
    """
    _ = year
    base_page = await discover_url(title, "series")
    if not base_page:
        raise HTTPException(
            status_code=404, detail=f"{_SOURCE}: no match for {title!r}"
        )
    try:
        return await fetch_episodes(base_page)
    except Exception as e:
        log.warning(
            "second_source_episodes_failed", source=_SOURCE, title=title, error=str(e)
        )
        raise HTTPException(
            status_code=502, detail=f"{_SOURCE} episodes failed: {e}"
        ) from e


@router.get(
    "/resolve",
    operation_id="repelisplus_resolve",
    response_model=RepelisplusResolveResponse,
    summary="Ad-free extraction from repelisplus (cuevana fallback)",
)
async def repelisplus_resolve(
    title: str = Query(..., min_length=1),
    content_type: ContentType = Query(..., alias="type"),
    season: int | None = Query(None, ge=1),
    episode: int | None = Query(None, ge=1),
    year: int | None = Query(None),
) -> RepelisplusResolveResponse:
    if content_type == "series" and (season is None or episode is None):
        raise HTTPException(
            status_code=400, detail="series requires season + episode"
        )
    try:
        # cuevana-registry-first, then the shared browser pipeline. See
        # pelisplushd/resolve.py for why: pelisplushd serves dood.to, which
        # cuevana's extractor resolves in ~1s, while the repelisplus browser
        # path (tuned for nupload/latlat) returned browser_no_stream on it.
        stream, tried = await resolve_pelisplushd(
            title=title,
            content_type=content_type,
            season=season,
            episode=episode,
            year=year,
        )
    except ExtractorError as e:
        log.warning(
            "second_source_resolve_failed", source=_SOURCE, title=title, error=str(e)
        )
        raise HTTPException(
            status_code=502, detail=f"{_SOURCE} extraction failed: {e}"
        ) from e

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
        from urllib.parse import urlsplit

        upstream_host = (urlsplit(stream.url).hostname or None)
    except Exception:
        pass
    return RepelisplusResolveResponse(
        stream_url=proxy_url,
        kind=stream.kind,
        upstream_host=upstream_host,
        # `source`/`provider_used` keep the literal "repelisplus" because the
        # frontend branches on them; this field carries the real backing site.
        providers_tried=([_SOURCE] + tried) if tried else [_SOURCE],
    )
