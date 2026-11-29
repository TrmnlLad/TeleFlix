"""Ad-free resolution for pelisplushd embeds.

Two-stage strategy, cuevana-first:

  1. Any embed whose server maps into cuevana's proven extractor registry
     (`registry.EXTRACTORS`) is resolved with THAT extractor. pelisplushd
     serves `dood.to/e/...`, and doodstream is cuevana's most reliable and
     fastest path — its HTTP extractor returns a signed mp4 CDN URL in ~1s.
     Routing through the repelisplus browser-capture pipeline instead just
     produced `browser_no_stream`, because that pipeline was tuned for
     repelisplus's nupload/latlat/waaw wrapper chain, not these hosts.

  2. Anything the registry doesn't know (pelistop/SBFast, uqload) falls back
     to the shared repelisplus pipeline, which descends wrappers and does a
     browser capture.

This is what "resolve like cuevana" means concretely: same registry, same
failover ordering, same ExtractedStream contract — only the site layer that
produced the embed list differs.
"""

from __future__ import annotations

import httpx

from app.extractors.cuevana.base import ExtractedStream, ExtractorError
from app.extractors.cuevana.registry import (
    EXTRACTORS,
    FAILOVER_ORDER,
    extract_with_failover,
    normalize_server,
)
from app.extractors.repelisplus.extract import extract_repelisplus
from app.logging_config import get_logger

from .discover import ContentType, discover_url, episode_url_for
from .embeds import fetch_embeds

log = get_logger(__name__)

_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _failover_rank(server: str) -> int:
    try:
        return FAILOVER_ORDER.index(server)
    except ValueError:
        return len(FAILOVER_ORDER)


async def resolve_pelisplushd(
    *,
    title: str,
    content_type: ContentType,
    season: int | None = None,
    episode: int | None = None,
    year: int | None = None,
) -> tuple[ExtractedStream, list[str]]:
    """Return (stream, providers_tried). Raises ExtractorError if all fail."""
    if content_type == "series" and (season is None or episode is None):
        raise ExtractorError("pelisplushd: series needs season + episode")

    page = await discover_url(title, content_type)
    if not page:
        raise ExtractorError(f"pelisplushd: no match for {title!r}")
    target = (
        episode_url_for(page, int(season or 1), int(episode or 1))
        if content_type == "series"
        else page
    )
    if not target:
        raise ExtractorError(f"pelisplushd: couldn't derive target from {page}")

    embeds_resp = await fetch_embeds(target)
    if not embeds_resp.embeds:
        raise ExtractorError(f"pelisplushd: no embeds at {target}")

    # Split by whether cuevana's registry can handle the host.
    known: list[tuple[str, str]] = []
    unknown: list[str] = []
    for em in embeds_resp.embeds:
        norm = normalize_server(em.server)
        if norm in EXTRACTORS:
            known.append((norm, em.url))
        else:
            unknown.append(em.server)
    known.sort(key=lambda t: _failover_rank(t[0]))

    tried: list[str] = []
    if known:
        log.info(
            "pelisplushd_resolve_via_cuevana_registry",
            title=title,
            known=[s for s, _ in known],
            unknown=unknown,
        )
        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(20.0, read=30.0),
                headers={"User-Agent": _UA},
            ) as client:
                stream, tried = await extract_with_failover(
                    known, client, max_attempts=len(known)
                )
            return stream, tried
        except ExtractorError as e:
            log.warning(
                "pelisplushd_cuevana_registry_failed", title=title, error=str(e)
            )

    # Fall back to the shared repelisplus browser pipeline for the hosts the
    # registry doesn't cover (pelistop/uqload) — or if the registry path lost.
    log.info("pelisplushd_resolve_fallback_repelisplus_pipeline", title=title)
    stream = await extract_repelisplus(
        title=title,
        content_type=content_type,
        season=season,
        episode=episode,
        year=year,
        discover=discover_url,
        episode_url=episode_url_for,
        embeds=fetch_embeds,
        source="pelisplushd",
    )
    return stream, tried + ["pelisplushd-pipeline"]
