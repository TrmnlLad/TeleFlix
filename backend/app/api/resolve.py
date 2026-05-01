"""POST /resolve — title or tmdb_id → embeddable VidFast URL + extracted streams."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter
from slugify import slugify

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import ExtractionFailed
from app.extractors import vidfast as vf_extractor
from app.logging_config import get_logger
from app.models.api import ResolveRequest, ResolveResponse
from app.resolvers import tmdb, vidfast
from app.validation import probe

router = APIRouter(tags=["resolve"])
log = get_logger(__name__)


@router.post(
    "/resolve",
    operation_id="resolve_title",
    response_model=ResolveResponse,
    summary="Resolve a title to a VidFast.pro URL",
    description=(
        "Resolves a movie or series (by free-text `title` OR canonical `tmdb_id`, plus "
        "optional season/episode) to:\n\n"
        "  - the iframe-embeddable VidFast page URL (`stream_url`), AND\n"
        "  - if `extract_stream=true`, the full list of distinct extracted server "
        "streams (`servers`), each with its own proxy m3u8. The frontend keeps the "
        "list and switches between servers client-side without additional backend calls."
    ),
)
async def resolve_title(req: ResolveRequest) -> ResolveResponse:
    settings = get_settings()
    cache = get_cache()

    cache_key = _resolve_cache_key(req)
    if not req.bypass_cache:
        cached = await cache.get(cache_key)
        if cached is not None:
            log.info("resolve_cache_hit", cache_key=cache_key)
            return ResolveResponse.model_validate(cached)
    else:
        await cache.delete(cache_key)
        log.info("resolve_cache_bypassed", cache_key=cache_key)

    log.info(
        "resolve_start",
        title=req.title,
        tmdb_id=req.tmdb_id,
        type=req.type,
        season=req.season,
        episode=req.episode,
    )

    if req.tmdb_id is not None:
        candidate = await tmdb.find_by_tmdb_id(tmdb_id=req.tmdb_id, type=req.type)
    else:
        assert req.title is not None
        candidate = await tmdb.find_title(title=req.title, type=req.type, year=req.year)

    if req.type == "series":
        assert req.season is not None and req.episode is not None
        await tmdb.assert_episode_exists(
            tmdb_id=int(candidate["id"]),
            season=req.season,
            episode=req.episode,
        )

    title = await tmdb.attach_imdb_id(candidate=candidate, type=req.type)

    next_episode_hint = (req.episode + 1) if req.type == "series" and req.episode else None
    iframe_url = vidfast.build_url(
        tmdb_id=title.tmdb_id,
        type=req.type,
        season=req.season,
        episode=req.episode,
        next_episode_hint=next_episode_hint,
    )

    await probe.probe(iframe_url)

    stream_kind: Literal["iframe", "hls"] = "iframe"
    servers_payload: list[dict[str, Any]] = []
    primary_m3u8: str | None = None

    if req.extract_stream:
        try:
            extract_key = _extract_cache_key(title.tmdb_id, req.type, req.season, req.episode)
            cached_extract = (
                None if req.bypass_cache else await cache.get(extract_key)
            )
            if cached_extract and "servers" in cached_extract:
                servers_payload = cached_extract["servers"]
                log.info(
                    "extract_cache_hit",
                    server_count=len(servers_payload),
                )
            else:
                if req.bypass_cache:
                    await cache.delete(extract_key)
                result = await vf_extractor.extract(
                    tmdb_id=title.tmdb_id,
                    type=req.type,
                    season=req.season,
                    episode=req.episode,
                )
                servers_payload = [s.model_dump() for s in result.servers]
                await cache.set(
                    extract_key,
                    result.model_dump(mode="json"),
                    ttl=settings.cache_ttl_m3u8_s,
                )
                log.info(
                    "extract_complete",
                    server_count=len(servers_payload),
                )

            if servers_payload:
                stream_kind = "hls"
                primary_m3u8 = servers_payload[0]["m3u8_url"]
        except ExtractionFailed as e:
            log.warning("extract_failed_falling_back_to_iframe", error=str(e))
            stream_kind = "iframe"
            servers_payload = []
            primary_m3u8 = None

    response = ResolveResponse(
        stream_url=iframe_url,
        imdb_id=title.imdb_id,
        tmdb_id=title.tmdb_id,
        canonical_title=title.canonical_title,
        year=title.year,
        type=req.type,
        season=req.season,
        episode=req.episode,
        source="vidfast.pro",
        stream_kind=stream_kind,
        m3u8=primary_m3u8,
        servers=servers_payload,
        resolved_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        ttl_seconds=settings.cache_ttl_stream_s,
    )

    await cache.set(
        cache_key,
        response.model_dump(mode="json"),
        ttl=settings.cache_ttl_stream_s,
    )
    return response


def _extract_cache_key(
    tmdb_id: int, type: str, season: int | None, episode: int | None
) -> str:
    """Cache key for the extracted server list. One key per (title, season, episode) —
    server-specific caching is gone now since extraction returns ALL servers in one pass."""
    return ":".join(
        [
            "extract",
            type,
            str(tmdb_id),
            str(season) if season is not None else "-",
            str(episode) if episode is not None else "-",
        ]
    )


def _resolve_cache_key(req: ResolveRequest) -> str:
    """Stable cache key for the resolve response. Prefers tmdb_id when present.
    Iframe-only and hls flavours cache independently."""
    if req.tmdb_id is not None:
        identity = f"id:{req.tmdb_id}"
    else:
        title = req.title or ""
        identity = f"q:{slugify(title)}:{req.year or '-'}"
    extraction_tag = "ex" if req.extract_stream else "if"
    return ":".join(
        [
            "resolve",
            req.type,
            identity,
            str(req.season) if req.season else "-",
            str(req.episode) if req.episode else "-",
            extraction_tag,
        ]
    )
