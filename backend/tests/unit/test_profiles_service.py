"""Unit tests for app/profiles/service.py — Bigplans4 §9.1 (11 tests)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import reset_settings_cache
from app.profiles import service
from app.profiles.models import ProfileRow
from app.profiles.schemas import ProfileCreate, ProfileUpdate


@pytest.fixture(autouse=True)
def _accounts_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seed an IPTV_ACCOUNTS pool so service._validate_account works."""
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1"},'
        '{"id":"backup","username":"u2","password":"p2"}]',
    )
    reset_settings_cache()


# ---------- create ----------


async def test_create_profile_happy_path(profiles_session: AsyncSession) -> None:
    payload = ProfileCreate(name="Living Room", account_id="primary", avatar_color="red")
    row = await service.create_profile(profiles_session, payload)
    assert row.name == "Living Room"
    assert row.account_id == "primary"
    assert row.avatar_color == "red"
    assert row.preferred_height is None
    assert len(row.id) >= 12  # token_urlsafe(12) → 16 url-safe chars
    assert row.created_at > 0
    assert row.last_used_at >= row.created_at


async def test_create_profile_duplicate_name_case_insensitive(
    profiles_session: AsyncSession,
) -> None:
    await service.create_profile(
        profiles_session,
        ProfileCreate(name="Bedroom", account_id="primary", avatar_color="blue"),
    )
    with pytest.raises(service.ProfileNameTaken):
        await service.create_profile(
            profiles_session,
            ProfileCreate(name="bedroom", account_id="backup", avatar_color="emerald"),
        )


async def test_create_profile_collision_handles_unicode_case_folding(
    profiles_session: AsyncSession,
) -> None:
    """German ß / Turkish i / Greek sigma cases that SQLite's ilike
    misses but Python's casefold catches."""
    await service.create_profile(
        profiles_session,
        ProfileCreate(name="Straße", account_id="primary", avatar_color="red"),
    )
    # casefold("STRASSE") == "strasse" == casefold("Straße")
    with pytest.raises(service.ProfileNameTaken):
        await service.create_profile(
            profiles_session,
            ProfileCreate(name="STRASSE", account_id="primary", avatar_color="blue"),
        )


async def test_create_profile_collision_handles_unicode_normalization(
    profiles_session: AsyncSession,
) -> None:
    """NFC vs NFD: precomposed é (U+00E9) vs decomposed e + combining
    acute (U+0065 U+0301) must collide."""
    await service.create_profile(
        profiles_session,
        ProfileCreate(name="Café", account_id="primary", avatar_color="red"),
    )
    with pytest.raises(service.ProfileNameTaken):
        await service.create_profile(
            profiles_session,
            ProfileCreate(name="Café", account_id="primary", avatar_color="blue"),
        )


async def test_create_profile_unknown_account(profiles_session: AsyncSession) -> None:
    with pytest.raises(service.UnknownAccount):
        await service.create_profile(
            profiles_session,
            ProfileCreate(name="Office", account_id="ghost", avatar_color="amber"),
        )


async def test_create_profile_with_preferred_height(profiles_session: AsyncSession) -> None:
    row = await service.create_profile(
        profiles_session,
        ProfileCreate(
            name="Kids", account_id="primary", avatar_color="rose", preferred_height=720
        ),
    )
    assert row.preferred_height == 720


# ---------- update ----------


async def test_update_profile_partial_only_changes_specified_fields(
    profiles_session: AsyncSession,
) -> None:
    row = await service.create_profile(
        profiles_session,
        ProfileCreate(name="Den", account_id="primary", avatar_color="cyan"),
    )
    updated = await service.update_profile(
        profiles_session, row.id, ProfileUpdate(avatar_color="violet")
    )
    assert updated.avatar_color == "violet"
    assert updated.name == "Den"  # unchanged
    assert updated.account_id == "primary"  # unchanged


async def test_update_profile_rename_collision(profiles_session: AsyncSession) -> None:
    a = await service.create_profile(
        profiles_session, ProfileCreate(name="Aaa", account_id="primary", avatar_color="red")
    )
    b = await service.create_profile(
        profiles_session, ProfileCreate(name="Bbb", account_id="primary", avatar_color="blue")
    )
    with pytest.raises(service.ProfileNameTaken):
        await service.update_profile(profiles_session, b.id, ProfileUpdate(name="Aaa"))
    # The non-renaming update path doesn't trip the collision check.
    same = await service.update_profile(profiles_session, a.id, ProfileUpdate(name="Aaa"))
    assert same.name == "Aaa"


async def test_update_profile_unknown_account(profiles_session: AsyncSession) -> None:
    row = await service.create_profile(
        profiles_session,
        ProfileCreate(name="Xxx", account_id="primary", avatar_color="red"),
    )
    with pytest.raises(service.UnknownAccount):
        await service.update_profile(
            profiles_session, row.id, ProfileUpdate(account_id="ghost")
        )


# ---------- delete ----------


async def test_delete_profile_nonexistent_raises(profiles_session: AsyncSession) -> None:
    with pytest.raises(service.ProfileNotFound):
        await service.delete_profile(profiles_session, "no-such-id")


async def test_delete_profile_removes_row(profiles_session: AsyncSession) -> None:
    row = await service.create_profile(
        profiles_session,
        ProfileCreate(name="Toggle", account_id="primary", avatar_color="orange"),
    )
    await service.delete_profile(profiles_session, row.id)
    await profiles_session.flush()
    result = await profiles_session.execute(
        select(ProfileRow).where(ProfileRow.id == row.id)
    )
    assert result.scalar_one_or_none() is None


# ---------- touch ----------


async def test_touch_profile_bumps_last_used_at_forward(
    profiles_session: AsyncSession,
) -> None:
    row = await service.create_profile(
        profiles_session, ProfileCreate(name="TestT", account_id="primary", avatar_color="red")
    )
    original = row.last_used_at
    # Force a known-newer last_used_at without sleeping in tests.
    row.last_used_at = original - 1000
    touched = await service.touch_profile(profiles_session, row.id)
    assert touched.last_used_at >= original


# ---------- list ----------


async def test_list_profiles_orders_by_last_used_desc(
    profiles_session: AsyncSession,
) -> None:
    a = await service.create_profile(
        profiles_session, ProfileCreate(name="Aaa", account_id="primary", avatar_color="red")
    )
    b = await service.create_profile(
        profiles_session, ProfileCreate(name="Bbb", account_id="primary", avatar_color="blue")
    )
    a.last_used_at = 1000
    b.last_used_at = 2000
    await profiles_session.flush()
    rows = await service.list_profiles(profiles_session)
    assert [r.id for r in rows] == [b.id, a.id]
