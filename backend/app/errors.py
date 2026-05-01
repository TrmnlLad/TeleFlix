"""Exception hierarchy for the scraper.

Each exception carries a stable `code` (string enum) and `status_code` (HTTP). The global
exception handler in `app.middleware.error_handler` translates instances of `ScraperError`
into the standard `ErrorEnvelope` response.
"""

from __future__ import annotations

from typing import Any


class ScraperError(Exception):
    """Base for all domain errors."""

    code: str = "SCRAPER_ERROR"
    status_code: int = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}


class ValidationError(ScraperError):
    code = "VALIDATION_ERROR"
    status_code = 422


class TitleNotFound(ScraperError):
    code = "TITLE_NOT_FOUND"
    status_code = 404


class AmbiguousTitle(ScraperError):
    code = "AMBIGUOUS_TITLE"
    status_code = 409


class EpisodeNotFound(ScraperError):
    code = "EPISODE_NOT_FOUND"
    status_code = 404


class UpstreamBlocked(ScraperError):
    code = "UPSTREAM_BLOCKED"
    status_code = 502


class ExtractionFailed(ScraperError):
    code = "EXTRACTION_FAILED"
    status_code = 502


class StreamUnavailable(ScraperError):
    code = "STREAM_UNAVAILABLE"
    status_code = 502


class UpstreamTimeout(ScraperError):
    code = "UPSTREAM_TIMEOUT"
    status_code = 504


class RateLimited(ScraperError):
    code = "RATE_LIMITED"
    status_code = 429


class ConfigurationError(ScraperError):
    code = "CONFIGURATION_ERROR"
    status_code = 500


# IPTV — Xtream provider errors. All inherit from ScraperError so the existing error
# envelope middleware handles them without modification.


class IPTVError(ScraperError):
    """Base for IPTV-specific failures."""

    code = "IPTV_ERROR"
    status_code = 502


class IPTVUnauthorized(IPTVError):
    """Provider returned 401/403 — credentials revoked or IP-blocked. Don't failover."""

    code = "IPTV_UNAUTHORIZED"
    status_code = 502


class IPTVUnavailable(IPTVError):
    """5xx / connect / timeout from a host. Failover-eligible."""

    code = "IPTV_UNAVAILABLE"
    status_code = 503


class IPTVAllHostsDown(IPTVError):
    """Failover exhausted across all configured hosts."""

    code = "IPTV_ALL_HOSTS_DOWN"
    status_code = 503


class IPTVChannelMissing(IPTVError):
    """Stream id not in the provider's catalogue."""

    code = "IPTV_CHANNEL_MISSING"
    status_code = 404


class IPTVSlotBusy(IPTVError):
    """Local single-slot is held by another active session."""

    code = "IPTV_SLOT_BUSY"
    status_code = 409


class IPTVSlotBusyUpstream(IPTVError):
    """Provider's active_cons >= max_connections — another device (e.g. phone) holds the slot."""

    code = "IPTV_SLOT_BUSY_UPSTREAM"
    status_code = 409


class IPTVUnsupported(IPTVError):
    """Provider doesn't expose this endpoint (e.g. xmltv.php, get_short_epg). Caller degrades."""

    code = "IPTV_UNSUPPORTED"
    status_code = 501
