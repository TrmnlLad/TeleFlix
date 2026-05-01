"""structlog configuration. JSON in non-dev, pretty console in dev."""

from __future__ import annotations

import logging
from typing import Any

import structlog

from app.config import Settings

# Field names whose VALUES are always replaced with [REDACTED]. Match is
# case-insensitive on the right-most segment of the key (e.g. nested in details).
_REDACT_KEYS: frozenset[str] = frozenset(
    {
        "iptv_username",
        "iptv_password",
        "password",
        "iptv_epg_admin_secret",
        "x_teleflix_admin",
    }
)


def _build_redactor(secrets: list[str]) -> structlog.types.Processor:
    """Return a structlog processor that:
      1. Replaces values for known-secret keys with [REDACTED].
      2. Replaces literal occurrences of `secrets` inside string values with [REDACTED].

    Both passes are necessary: dev code might log `iptv_username=foo` (key match)
    or include the raw value embedded in a URL or error string (substring match).
    """
    secret_set = [s for s in secrets if s]

    def _scrub(value: Any) -> Any:
        if isinstance(value, str):
            for s in secret_set:
                if s and s in value:
                    value = value.replace(s, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {k: _scrub_field(k, v) for k, v in value.items()}
        if isinstance(value, list):
            return [_scrub(v) for v in value]
        if isinstance(value, tuple):
            return tuple(_scrub(v) for v in value)
        return value

    def _scrub_field(key: str, value: Any) -> Any:
        if isinstance(key, str) and key.lower() in _REDACT_KEYS:
            return "[REDACTED]" if value not in (None, "") else value
        return _scrub(value)

    def processor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        return {k: _scrub_field(k, v) for k, v in event_dict.items()}

    return processor


def configure_logging(settings: Settings) -> None:
    level = getattr(logging, settings.log_level, logging.INFO)
    logging.basicConfig(format="%(message)s", level=level)

    redact = _build_redactor(
        [
            settings.iptv_username,
            settings.iptv_password,
            settings.iptv_epg_admin_secret,
        ]
    )

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        redact,
    ]

    if settings.environment == "dev":
        renderer: structlog.types.Processor = structlog.dev.ConsoleRenderer(colors=True)
    else:
        renderer = structlog.processors.JSONRenderer()

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> Any:
    """Return a structlog BoundLogger.

    Annotated as `Any` because structlog's BoundLogger generic is awkward to import without
    pinning to a private module. The behaviour is identical.
    """
    return structlog.get_logger(name) if name else structlog.get_logger()
