"""IPTV (Xtream-Codes) integration package.

Implements the Live TV / VOD / Series + EPG feature per
``iptv technical architecture.md`` (project root). Parallel to the existing
TMDB/VidFast pipeline — shares the cache, error hierarchy, and structlog
pipeline; touches none of the extractor or resolve flow.
"""
