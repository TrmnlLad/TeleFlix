"""Season/episode listing from a pelisplushd series page.

Why this exists: cuevana3's episode index is badly incomplete for some shows.
For "La familia P. Luche" it lists 11 episodes with large gaps (S1 has only
3, 6, 9, 28, 32, 35, 38) while pelisplushd carries the full 81 (S1 1-39,
S2 1-24, S3 1-18). The frontend offers this as an alternative source so the
user can pick whichever index is actually complete for a given series.

Page markup (verified 2026-07-22 on /serie/la-familia-peluche):

    <a href="/serie/{slug}/temporada/{S}/capitulo/{E}"
       class="btn btn btn-primary btn-block">T1 - E2: Episode name</a>

The label carries the display name after the `T{S} - E{N}:` prefix; it is
frequently empty, in which case we synthesize "Episodio {N}" so the UI always
has something to render.

Response shape intentionally mirrors /cuevana/title/{id}/episodes so the
existing episode-grid component renders it with no branching.
"""

from __future__ import annotations

import html as _html
import re

from pydantic import BaseModel

from app.cache.factory import get_cache
from app.logging_config import get_logger

from app.extractors.repelisplus.client import http_get

from .discover import PELISPLUSHD_BASE

log = get_logger(__name__)

_EPISODES_TTL_S = 6 * 3600

# Capture the episode anchor plus its label text in one pass so the name stays
# associated with the right S/E even when the site reorders seasons.
_EP_LINK_RE = re.compile(
    r'href="(?:' + re.escape(PELISPLUSHD_BASE) + r')?'
    r'/serie/([^/"]+)/temporada/(\d+)/capitulo/(\d+)"[^>]*>([^<]{0,120})</a>',
    re.IGNORECASE,
)
# "T1 - E2: Some name" → "Some name"
_LABEL_PREFIX_RE = re.compile(r"^\s*T\d+\s*-\s*E\d+\s*:?\s*", re.IGNORECASE)


class PelisplushdEpisode(BaseModel):
    season_number: int
    episode_number: int
    name: str | None = None
    overview: str | None = None
    runtime_minutes: int | None = None
    still_url: str | None = None
    slug: str | None = None


class PelisplushdEpisodesResponse(BaseModel):
    """Mirrors CuevanaEpisodesResponse: `seasons` is a list of per-season
    lists so the frontend can render tabs without regrouping."""

    source: str = "pelisplushd"
    series_url: str
    total_episodes: int
    seasons: list[list[PelisplushdEpisode]]


async def fetch_episodes(
    series_url: str, *, bypass_cache: bool = False
) -> PelisplushdEpisodesResponse:
    cache = get_cache()
    key = f"pelisplushd:episodes:{series_url}"
    if not bypass_cache:
        cached = await cache.get(key)
        if cached:
            try:
                return PelisplushdEpisodesResponse.model_validate(cached)
            except Exception:
                log.warning("pelisplushd_episodes_cache_invalid", url=series_url)

    r = await http_get(series_url, referer=f"{PELISPLUSHD_BASE}/")
    if r.status_code != 200:
        raise RuntimeError(
            f"pelisplushd_episodes_fetch_failed: {series_url} status={r.status_code}"
        )

    by_season: dict[int, dict[int, PelisplushdEpisode]] = {}
    for m in _EP_LINK_RE.finditer(r.text):
        slug, s_raw, e_raw, label = m.group(1), m.group(2), m.group(3), m.group(4)
        try:
            season, episode = int(s_raw), int(e_raw)
        except ValueError:
            continue
        name = _LABEL_PREFIX_RE.sub("", _html.unescape(label)).strip()
        # De-dupe on (season, episode): the page repeats links across tab
        # panes, and a later duplicate may carry an empty label — keep the
        # first non-empty name we saw rather than letting a blank overwrite it.
        slot = by_season.setdefault(season, {})
        existing = slot.get(episode)
        if existing is not None and (existing.name or "").strip():
            continue
        slot[episode] = PelisplushdEpisode(
            season_number=season,
            episode_number=episode,
            name=name or f"Episodio {episode}",
            slug=f"/serie/{slug}/temporada/{season}/capitulo/{episode}",
        )

    seasons = [
        [by_season[s][e] for e in sorted(by_season[s])] for s in sorted(by_season)
    ]
    total = sum(len(x) for x in seasons)
    resp = PelisplushdEpisodesResponse(
        series_url=series_url, total_episodes=total, seasons=seasons
    )
    log.info(
        "pelisplushd_episodes_ok",
        url=series_url[:110],
        total=total,
        per_season={str(s): len(by_season[s]) for s in sorted(by_season)},
    )
    await cache.set(key, resp.model_dump(mode="json"), ttl=_EPISODES_TTL_S)
    return resp
