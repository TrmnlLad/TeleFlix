"""Reconciliation tests — Bigplans4 §9.3 (2 tests + 1 idempotency)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import reset_settings_cache
from app.profiles.models import ProfileRow
from app.profiles.reconciliation import reconcile_accounts


@pytest.fixture(autouse=True)
def _accounts_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pool has primary + backup; profiles bound to "removed-account" are stale.
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1"},'
        '{"id":"backup","username":"u2","password":"p2"}]',
    )
    reset_settings_cache()


async def _seed(session: AsyncSession) -> None:
    session.add_all(
        [
            ProfileRow(id="a", name="Alive", account_id="primary", avatar_color="red"),
            ProfileRow(id="b", name="Stale", account_id="removed-account", avatar_color="blue"),
            ProfileRow(id="c", name="Stale2", account_id="also-gone", avatar_color="emerald"),
        ]
    )
    await session.flush()


async def test_reconcile_nulls_only_unknown_account_ids(
    profiles_session: AsyncSession,
) -> None:
    await _seed(profiles_session)
    nulled = await reconcile_accounts(profiles_session)
    assert nulled == 2
    rows = (await profiles_session.execute(select(ProfileRow))).scalars().all()
    by_id = {r.id: r for r in rows}
    assert by_id["a"].account_id == "primary"
    assert by_id["b"].account_id is None
    assert by_id["c"].account_id is None


async def test_reconcile_is_idempotent(profiles_session: AsyncSession) -> None:
    await _seed(profiles_session)
    first = await reconcile_accounts(profiles_session)
    second = await reconcile_accounts(profiles_session)
    assert first == 2
    assert second == 0


async def test_reconcile_empty_db_noop(profiles_session: AsyncSession) -> None:
    nulled = await reconcile_accounts(profiles_session)
    assert nulled == 0
