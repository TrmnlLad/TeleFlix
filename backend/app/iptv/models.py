"""Pydantic models for the Xtream-Codes JSON API payloads.

Field set matches what `candycloudtrex.{fyi,men}` actually returns (probed
2026-04-27 — see ``iptv technical architecture.md`` §3.2). Only the fields
the rest of the backend uses are modelled; everything else is ignored via
``extra="ignore"`` so a future provider quirk doesn't break parsing.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _IPTVBase(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


# ---------- auth ----------


class AuthUserInfo(_IPTVBase):
    status: str = ""
    exp_date: int | None = None
    is_trial: int = 0
    active_cons: int = 0
    max_connections: int = 1
    allowed_output_formats: list[str] = Field(default_factory=list)


class AuthServerInfo(_IPTVBase):
    url: str = ""
    port: int | None = None
    https_port: int | None = None
    server_protocol: str = "http"
    timezone: str = "UTC"


class AuthInfo(_IPTVBase):
    user_info: AuthUserInfo = Field(default_factory=AuthUserInfo)
    server_info: AuthServerInfo = Field(default_factory=AuthServerInfo)


# ---------- categories ----------


class Category(_IPTVBase):
    category_id: str
    category_name: str
    parent_id: int = 0


# ---------- live channels ----------


class LiveChannel(_IPTVBase):
    stream_id: int
    num: int = 0
    name: str
    stream_type: str = "live"
    stream_icon: str | None = None
    epg_channel_id: str | None = None
    category_id: str | None = None
    category_ids: list[int] = Field(default_factory=list)
    is_adult: int = 0
    tv_archive: int = 0
    tv_archive_duration: int = 0
    custom_sid: str | None = None
    added: str | None = None
    direct_source: str = ""


# ProfileResponse moved to ``app/profiles/schemas.py`` in Bigplans4 —
# the new shape is DB-backed and includes id, name, account_id,
# avatar_color, preferred_height, created_at, last_used_at.
