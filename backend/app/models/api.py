"""Public API request/response models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ContentType = Literal["movie", "series"]


class ResolveRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description=(
            "Free-text movie or series title. Either `title` or `tmdb_id` must be provided. "
            "When both are present, `tmdb_id` wins (skips the TMDB search step)."
        ),
        examples=["Brooklyn Nine-Nine", "Inception"],
    )
    tmdb_id: int | None = Field(
        default=None,
        ge=1,
        description=(
            "TMDB identifier. When provided, the resolver fetches metadata directly and "
            "skips the title search — faster and avoids ambiguous-title errors."
        ),
    )
    type: ContentType = Field(..., description="Content kind.")
    season: int | None = Field(
        default=None,
        ge=1,
        le=200,
        description="Season number; required when type='series'.",
    )
    episode: int | None = Field(
        default=None,
        ge=1,
        le=2000,
        description="Episode number; required when type='series'.",
    )
    year: int | None = Field(
        default=None,
        ge=1888,
        le=2100,
        description="Release year hint for disambiguation.",
    )
    extract_stream: bool = Field(
        default=False,
        description=(
            "When true, the backend launches a real browser to extract the underlying HLS "
            "playlist URL (m3u8) from VidFast and returns it alongside the iframe URL. "
            "The frontend can play the m3u8 directly with hls.js — no VidFast UI, no ads. "
            "Adds 5-15s on cache miss. See docs/phase4-spec.md."
        ),
    )
    bypass_cache: bool = Field(
        default=False,
        description=(
            "Force a fresh resolve, ignoring cached response and any cached m3u8. Use when "
            "playback breaks (token expired, segment 403, source went stale)."
        ),
    )

    @model_validator(mode="after")
    def _validate(self) -> ResolveRequest:
        if not self.title and self.tmdb_id is None:
            raise ValueError("Either `title` or `tmdb_id` is required")
        if self.type == "series" and (self.season is None or self.episode is None):
            raise ValueError("season and episode are required for type='series'")
        if self.type == "movie" and (self.season is not None or self.episode is not None):
            raise ValueError("season and episode are not allowed for type='movie'")
        return self


class ServerInfo(BaseModel):
    """One distinct VidFast server stream. Each carries its own playable proxy URL —
    the frontend keeps the full list and switches between them client-side."""

    name: str = Field(..., description="VidFast's internal name (e.g. 'vEdge', 'vFast', 'Max').")
    label: str = Field(..., description="UI-friendly label (e.g. 'Standard', '4K', 'Alternative').")
    m3u8_url: str = Field(..., description="Proxy URL to feed hls.js.")
    is_default: bool = Field(default=False)
    is_4k: bool = Field(default=False)
    audio: str = Field(default="")


class ResolveResponse(BaseModel):
    stream_url: str = Field(
        ...,
        description="Embeddable VidFast.pro URL. Frontend renders this in an <iframe>.",
    )
    imdb_id: str = Field(
        ...,
        pattern=r"^tt\d{7,9}$",
        description="IMDB identifier, e.g. 'tt1375666'.",
    )
    tmdb_id: int = Field(
        ...,
        ge=1,
        description="TMDB identifier — the key VidFast actually uses to construct URLs.",
    )
    canonical_title: str = Field(
        ...,
        description="Resolved title from TMDB.",
    )
    year: int | None = Field(
        default=None,
        description="Resolved release / first-air year, if known.",
    )
    type: ContentType = Field(...)
    season: int | None = Field(default=None)
    episode: int | None = Field(default=None)
    source: Literal["vidfast.pro"] = Field(
        default="vidfast.pro",
        description="The third-party source that hosts the player.",
    )
    stream_kind: Literal["iframe", "hls"] = Field(
        default="iframe",
        description=(
            "How `stream_url` should be played. 'iframe' = embed the page (default, "
            "VidFast UI + their ads). 'hls' = play `m3u8` directly with hls.js (ad-free, "
            "available only when `extract_stream=true` was sent)."
        ),
    )
    m3u8: str | None = Field(
        default=None,
        description=(
            "Convenience: the first (default) server's m3u8 URL. The same value is the "
            "first item's `m3u8_url` in `servers`. Populated when `stream_kind == 'hls'`."
        ),
    )
    servers: list[ServerInfo] = Field(
        default_factory=list,
        description=(
            "All distinct extracted streams for this title. Each carries its own proxy "
            "URL and can be played by hls.js. The frontend keeps the full list and "
            "switches between them in-place — no additional backend calls needed."
        ),
    )
    resolved_at: str = Field(
        ...,
        description="ISO-8601 UTC timestamp of when this resolution was computed.",
    )
    ttl_seconds: int = Field(
        ...,
        ge=0,
        description="How long the client may safely cache this URL.",
    )


class ErrorBody(BaseModel):
    code: str = Field(
        ...,
        description="Stable machine-readable code; see the error taxonomy in scraper-spec.md §11.",
    )
    message: str = Field(
        ...,
        description="Human-readable summary, safe to surface in UI.",
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description="Structured context for the specific error code.",
    )
    request_id: str = Field(
        ...,
        description="Trace ID — match this in logs / support tickets.",
    )


class ErrorEnvelope(BaseModel):
    error: ErrorBody


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ReadinessCheck(BaseModel):
    ok: bool
    detail: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, ReadinessCheck]


class VersionResponse(BaseModel):
    version: str
    git_sha: str
    environment: str
