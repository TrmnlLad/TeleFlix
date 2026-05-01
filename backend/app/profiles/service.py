"""Profiles service layer (Bigplans4 §4.4).

Business logic. Router is a thin HTTP wrapper. Service functions DO NOT
commit — the get_db dependency owns the transaction boundary.

Exceptions inherit from ScraperError so the global error handler turns
them into the standard ErrorEnvelope automatically. Codes:

  PROFILE_NOT_FOUND          404
  PROFILE_NAME_TAKEN         409
  PROFILE_UNKNOWN_ACCOUNT    400
"""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence
from secrets import token_urlsafe

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.errors import ScraperError
from app.profiles.models import ProfileRow, _now_unix
from app.profiles.schemas import ProfileCreate, ProfileUpdate


def _normalize_name(name: str) -> str:
    """NFKC + casefold for collision detection. Handles Unicode case
    pairs SQLite's LIKE / ilike misses (German ß, Turkish dotted i,
    Greek sigma forms, NFC vs NFD precomposed/decomposed, etc.).

    Storage stays faithful to user input — only the comparison key is
    normalized. This is consistent with the Bigplans4 §3.1 decision to
    not COLLATE NOCASE the column and do collision logic at the
    application layer.
    """
    return unicodedata.normalize("NFKC", name).casefold()


class ProfileNotFound(ScraperError):
    code = "PROFILE_NOT_FOUND"
    status_code = 404


class ProfileNameTaken(ScraperError):
    code = "PROFILE_NAME_TAKEN"
    status_code = 409


class UnknownAccount(ScraperError):
    code = "PROFILE_UNKNOWN_ACCOUNT"
    status_code = 400


def _new_id() -> str:
    """16 url-safe chars; collision-resistant for household scale."""
    return token_urlsafe(12)


def _validate_account(account_id: str | None) -> None:
    """Raise UnknownAccount if account_id is set but not in env. None is
    allowed (orphaned profile, awaiting reassignment)."""
    if account_id is None:
        return
    settings = get_settings()
    valid = {a.id for a in settings.accounts}
    if account_id not in valid:
        raise UnknownAccount(
            f"account {account_id!r} is not in IPTV_ACCOUNTS",
            details={"account_id": account_id, "valid": sorted(valid)},
        )


async def list_profiles(session: AsyncSession) -> Sequence[ProfileRow]:
    result = await session.execute(
        select(ProfileRow).order_by(ProfileRow.last_used_at.desc())
    )
    return result.scalars().all()


async def get_profile(session: AsyncSession, profile_id: str) -> ProfileRow:
    row = await session.get(ProfileRow, profile_id)
    if row is None:
        raise ProfileNotFound(
            f"profile {profile_id!r} not found",
            details={"profile_id": profile_id},
        )
    return row


async def create_profile(session: AsyncSession, payload: ProfileCreate) -> ProfileRow:
    _validate_account(payload.account_id)
    # NFKC + casefold collision check at the app layer. Compare in
    # Python over the full row set — household catalogs are <100 rows
    # in practice, the linear scan is irrelevant. Doing it in Python
    # gives us full Unicode case folding which SQLite's ilike does not.
    new_norm = _normalize_name(payload.name)
    all_rows = (await session.execute(select(ProfileRow))).scalars().all()
    if any(_normalize_name(r.name) == new_norm for r in all_rows):
        raise ProfileNameTaken(
            f"profile name {payload.name!r} is already taken",
            details={"name": payload.name},
        )
    row = ProfileRow(
        id=_new_id(),
        name=payload.name,
        account_id=payload.account_id,
        avatar_color=payload.avatar_color,
        preferred_height=payload.preferred_height,
    )
    session.add(row)
    try:
        # Surface IntegrityError before commit (race with another in-flight
        # create on the same name).
        await session.flush()
    except IntegrityError as e:
        raise ProfileNameTaken(
            f"profile name {payload.name!r} is already taken",
            details={"name": payload.name},
        ) from e
    return row


async def update_profile(
    session: AsyncSession, profile_id: str, payload: ProfileUpdate
) -> ProfileRow:
    row = await get_profile(session, profile_id)
    if payload.name is not None and payload.name != row.name:
        new_norm = _normalize_name(payload.name)
        result = await session.execute(
            select(ProfileRow).where(ProfileRow.id != profile_id)
        )
        if any(_normalize_name(r.name) == new_norm for r in result.scalars()):
            raise ProfileNameTaken(
                f"profile name {payload.name!r} is already taken",
                details={"name": payload.name},
            )
        row.name = payload.name
    if payload.account_id is not None:
        _validate_account(payload.account_id)
        row.account_id = payload.account_id
    if payload.avatar_color is not None:
        row.avatar_color = payload.avatar_color
    if payload.preferred_height is not None:
        row.preferred_height = payload.preferred_height
    return row


async def delete_profile(session: AsyncSession, profile_id: str) -> None:
    row = await get_profile(session, profile_id)
    await session.delete(row)


async def touch_profile(session: AsyncSession, profile_id: str) -> ProfileRow:
    row = await get_profile(session, profile_id)
    row.last_used_at = _now_unix()
    return row
