"""Pydantic API schemas for the profiles surface (Bigplans4 §3.3).

Strict input validation (``extra="forbid"``). ``AvatarColor`` and
``PreferredHeight`` are ``Literal`` types so OpenAPI emits enum
constraints and the generated TypeScript surface is union-literal — the
frontend gets compile-time safety on swatch picks.

Single source of truth for the avatar palette: this module's
``AvatarColor`` literal. The frontend mirrors the same hex map in
``components/profile/avatar-colors.ts``; both files cite each other.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# Mirrored on the frontend in `components/profile/avatar-colors.ts`. If you
# add a swatch here, add the matching hex value over there in the same PR.
AvatarColor = Literal[
    "red",
    "orange",
    "amber",
    "emerald",
    "cyan",
    "blue",
    "violet",
    "rose",
]
PreferredHeight = Literal[720, 1080, 2160]


class ProfileResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    account_id: str | None
    avatar_color: AvatarColor
    preferred_height: PreferredHeight | None
    created_at: int
    last_used_at: int


class ProfileCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(..., min_length=3, max_length=30)
    # Optional: a fresh install without IPTV has no accounts to pin. The
    # profile still works for movies and series; an account can be set later.
    account_id: str | None = None
    avatar_color: AvatarColor
    preferred_height: PreferredHeight | None = None

    @field_validator("name")
    @classmethod
    def _trim_and_check(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 3 or len(s) > 30:
            raise ValueError("name must be 3-30 chars after trimming")
        return s


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=3, max_length=30)
    account_id: str | None = None
    avatar_color: AvatarColor | None = None
    preferred_height: PreferredHeight | None = None

    @field_validator("name")
    @classmethod
    def _trim_and_check(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if len(s) < 3 or len(s) > 30:
            raise ValueError("name must be 3-30 chars after trimming")
        return s


class PublicAccount(BaseModel):
    """Credentials-stripped projection of ``app.iptv.accounts.Account``.

    Type-system-enforced safety: the wizard's account dropdown calls
    ``GET /accounts/public`` and gets EXACTLY ``{id, label}[]`` back —
    no path to a credential leak through the OpenAPI surface.
    """

    model_config = ConfigDict(extra="forbid")
    id: str
    label: str
