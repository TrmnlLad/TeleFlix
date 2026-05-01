"""Internal DTOs used by resolvers and cache layers. Not exposed via the API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ContentType = Literal["movie", "series"]


class ResolvedTitle(BaseModel):
    imdb_id: str = Field(..., pattern=r"^tt\d{7,9}$")
    tmdb_id: int = Field(..., ge=1)
    canonical_title: str
    year: int | None = None
    type: ContentType


class ProbeResult(BaseModel):
    ok: bool
    status_code: int
    detail: str | None = None
