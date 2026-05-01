"""VidFast.pro URL composer. Pure functions — no I/O.

URL patterns (verified by probe — see scraper-spec.md §1):
  movie:  https://vidfast.pro/movie/{tmdb_id}
  series: https://vidfast.pro/tv/{tmdb_id}/{season}/{episode}[?next-ep={episode+1}]
"""

from __future__ import annotations

from typing import Literal

from app.config import get_settings
from app.errors import ValidationError

ContentType = Literal["movie", "series"]


def build_url(
    *,
    tmdb_id: int,
    type: ContentType,
    season: int | None = None,
    episode: int | None = None,
    next_episode_hint: int | None = None,
) -> str:
    base = get_settings().vidfast_base_url.rstrip("/")

    if type == "movie":
        if season is not None or episode is not None:
            raise ValidationError("season/episode are not allowed for type='movie'")
        return f"{base}/movie/{tmdb_id}"

    if season is None or episode is None:
        raise ValidationError("season and episode are required for type='series'")
    if season < 1 or episode < 1:
        raise ValidationError("season and episode must be >= 1")

    url = f"{base}/tv/{tmdb_id}/{season}/{episode}"
    if next_episode_hint is not None and next_episode_hint > episode:
        url = f"{url}?next-ep={next_episode_hint}"
    return url
