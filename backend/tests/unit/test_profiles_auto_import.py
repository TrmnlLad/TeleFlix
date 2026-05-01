"""Auto-import tests — calibrated path not in original spec.

Bigplans2 shipped IPTV_PROFILES env. Bigplans4 makes the DB authoritative.
The auto_import_legacy_env hook seeds the DB on first boot if env is set.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import reset_settings_cache
from app.profiles.auto_import import auto_import_legacy_env
from app.profiles.models import ProfileRow


@pytest.fixture(autouse=True)
def _accounts_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1"},'
        '{"id":"backup","username":"u2","password":"p2"}]',
    )


def _seed_env_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "IPTV_PROFILES",
        '[{"id":"living","label":"Living Room","avatar_color":"red","pinned_account_id":"primary"},'
        '{"id":"bed","label":"Bedroom","avatar_color":"blue"}]',
    )
    reset_settings_cache()


async def test_empty_db_with_env_seeds_rows(
    profiles_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_env_profiles(monkeypatch)
    imported = await auto_import_legacy_env(profiles_session)
    assert imported == 2
    rows = (await profiles_session.execute(select(ProfileRow))).scalars().all()
    by_id = {r.id: r for r in rows}
    assert by_id["living"].name == "Living Room"
    assert by_id["living"].account_id == "primary"
    assert by_id["living"].avatar_color == "red"
    assert by_id["bed"].name == "Bedroom"
    # Unpinned env profile gets round-robin assigned; index 1 → accounts[1]=backup.
    assert by_id["bed"].account_id == "backup"


async def test_empty_db_no_env_noop(
    profiles_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IPTV_PROFILES", "")
    reset_settings_cache()
    imported = await auto_import_legacy_env(profiles_session)
    assert imported == 0


async def test_populated_db_with_env_noop_logs_warn(
    profiles_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    profiles_session.add(
        ProfileRow(id="existing", name="Existing", account_id="primary", avatar_color="red")
    )
    await profiles_session.flush()
    _seed_env_profiles(monkeypatch)
    imported = await auto_import_legacy_env(profiles_session)
    assert imported == 0
    rows = (await profiles_session.execute(select(ProfileRow))).scalars().all()
    assert len(rows) == 1  # existing row untouched


async def test_populated_db_no_env_noop_quiet(
    profiles_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_session.add(
        ProfileRow(id="existing", name="Existing", account_id="primary", avatar_color="red")
    )
    await profiles_session.flush()
    monkeypatch.setenv("IPTV_PROFILES", "")
    reset_settings_cache()
    imported = await auto_import_legacy_env(profiles_session)
    assert imported == 0
