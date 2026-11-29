"""pelisplushd.la second-source provider.

Drop-in replacement for the repelisplus discovery/embed layer. The extraction
machinery (wrapper descent, browser capture, segment validation) is shared and
lives in `app.extractors.repelisplus.extract` — it is provider-agnostic and
operates on the uqload/dood/pelistop wrapper URLs this site exposes.
"""

from .discover import (
    PELISPLUSHD_BASE,
    ContentType,
    discover_url,
    episode_url_for,
)
from .embeds import fetch_embeds
from .episodes import (
    PelisplushdEpisode,
    PelisplushdEpisodesResponse,
    fetch_episodes,
)
from .resolve import resolve_pelisplushd

__all__ = [
    "PELISPLUSHD_BASE",
    "ContentType",
    "discover_url",
    "episode_url_for",
    "PelisplushdEpisode",
    "PelisplushdEpisodesResponse",
    "fetch_embeds",
    "fetch_episodes",
    "resolve_pelisplushd",
]
