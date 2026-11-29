"""Cuevana3 provider extractors.

One module per upstream provider (voe.sx, doodstream, streamtape, etc.).
Each module exposes `async def extract(url, client) -> ExtractedStream`
that turns the provider's embed page into a direct video URL.

Registry maps cuevana's `server` field (e.g. "streamwish") to the
corresponding extractor and defines failover order.
"""

from .base import (
    DEFAULT_UA,
    ExtractedStream,
    ExtractorError,
    StreamKind,
    jsunpack_search,
)
from .registry import EXTRACTORS, FAILOVER_ORDER, extract_with_failover

__all__ = [
    "DEFAULT_UA",
    "EXTRACTORS",
    "ExtractedStream",
    "ExtractorError",
    "FAILOVER_ORDER",
    "StreamKind",
    "extract_with_failover",
    "jsunpack_search",
]
