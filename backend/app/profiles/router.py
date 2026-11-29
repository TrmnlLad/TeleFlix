"""Profiles HTTP router + accounts/public router (Bigplans4 §4.5).

Thin: delegates to service. Touches the in-memory cache after every
successful mutation so the slot manager picks up the change without a
DB round-trip.
"""

from __future__ import annotations

from fastapi import APIRouter, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.logging_config import get_logger
from app.profiles import cache, service
from app.profiles.db import SessionDep
from app.profiles.schemas import (
    ProfileCreate,
    ProfileResponse,
    ProfileUpdate,
    PublicAccount,
)

router = APIRouter(prefix="/profiles", tags=["profiles"])
log = get_logger(__name__)


@router.get(
    "",
    operation_id="profiles_list",
    response_model=list[ProfileResponse],
    summary="List all profiles, most-recently-used first",
)
async def list_profiles(session: AsyncSession = SessionDep) -> list[ProfileResponse]:
    rows = await service.list_profiles(session)
    return [r.to_response() for r in rows]


@router.post(
    "",
    operation_id="profiles_create",
    response_model=ProfileResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new profile",
)
async def create_profile(
    payload: ProfileCreate, session: AsyncSession = SessionDep
) -> ProfileResponse:
    row = await service.create_profile(session, payload)
    await session.flush()
    cache.touch(row)
    log.info(
        "profiles_created",
        profile_id=row.id,
        name=row.name,
        account_id=row.account_id,
        avatar_color=row.avatar_color,
    )
    return row.to_response()


@router.patch(
    "/{profile_id}",
    operation_id="profiles_update",
    response_model=ProfileResponse,
    summary="Update profile fields (partial)",
)
async def update_profile(
    profile_id: str,
    payload: ProfileUpdate,
    session: AsyncSession = SessionDep,
) -> ProfileResponse:
    row = await service.update_profile(session, profile_id, payload)
    cache.touch(row)
    log.info(
        "profiles_updated",
        profile_id=profile_id,
        fields=[k for k, v in payload.model_dump(exclude_none=True).items()],
    )
    return row.to_response()


@router.delete(
    "/{profile_id}",
    operation_id="profiles_delete",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a profile",
)
async def delete_profile(
    profile_id: str, session: AsyncSession = SessionDep
) -> None:
    await service.delete_profile(session, profile_id)
    cache.evict(profile_id)
    log.info("profiles_deleted", profile_id=profile_id)


@router.post(
    "/{profile_id}/touch",
    operation_id="profiles_touch",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Bump last_used_at for the picker's recency ordering",
)
async def touch_profile(
    profile_id: str, session: AsyncSession = SessionDep
) -> None:
    row = await service.touch_profile(session, profile_id)
    cache.touch(row)
    log.info("profiles_touched", profile_id=profile_id, source="api")


# Mounted under a different prefix; lives in router.py for proximity to
# the wizard's account-dropdown callsite.
accounts_router = APIRouter(prefix="/accounts", tags=["profiles"])


@accounts_router.get(
    "/public",
    operation_id="accounts_public_list",
    response_model=list[PublicAccount],
    summary="List configured Xtream accounts (id + label only — credentials stripped)",
)
async def list_public_accounts() -> list[PublicAccount]:
    settings = get_settings()
    # With Live TV off there is nothing to pick; the first-run wizard hides
    # the account step instead of offering the synthetic "Default" account.
    if not settings.iptv_enabled:
        return []
    return [
        PublicAccount(id=a.id, label=a.label or a.id)
        for a in settings.accounts
    ]
