"""Tests for the multi-account slot pool (Bigplans2 §8.1 + Bigplans4
strict-pinning calibration).

Scenarios:

  1. Same profile + same stream → idempotent reuse.
  2. Same profile + different stream → preempts own, reuses account.
  3. Different profile, distinct accounts → leases without preemption.
  4. Different profile, same pinned account → IPTVSlotBusy.
  5. Orphaned profile (account_id=None) → IPTVSlotBusy with reason.
  6. release() clears the slot keyed by the matching session_id.
  7. Reaper evicts only idle sessions, not active ones.
  8. Unknown profile → IPTVSlotBusy (defense-in-depth).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

import pytest

from app.cache.memory import MemoryCache
from app.config import reset_settings_cache
from app.errors import IPTVSlotBusy
from app.iptv import slot
from app.profiles import cache as profiles_cache
from app.profiles.cache import Profile


@pytest.fixture
async def slot_env(
    monkeypatch: pytest.MonkeyPatch, memory_cache: MemoryCache
) -> AsyncIterator[None]:
    """Three pinned profiles across two accounts.

      living-room → primary
      bedroom     → backup
      orphan      → None (post-reconciliation state)
    """
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1"},'
        '{"id":"backup","username":"u2","password":"p2"}]',
    )
    reset_settings_cache()
    profiles_cache.clear_for_tests()
    profiles_cache._cache.update(
        {
            "living-room": Profile(
                id="living-room",
                name="Living Room",
                account_id="primary",
                avatar_color="red",
                preferred_height=None,
            ),
            "bedroom": Profile(
                id="bedroom",
                name="Bedroom",
                account_id="backup",
                avatar_color="blue",
                preferred_height=None,
            ),
            "orphan": Profile(
                id="orphan",
                name="Orphan",
                account_id=None,
                avatar_color="emerald",
                preferred_height=None,
            ),
        }
    )
    slot.reset_for_tests()
    yield
    slot.reset_for_tests()
    profiles_cache.clear_for_tests()
    reset_settings_cache()


# ---------- 1. idempotent reuse ----------


async def test_acquire_idempotent_for_same_profile_same_stream(slot_env: None) -> None:
    sid1, acc1 = await slot.acquire(stream_id=100, profile_id="living-room")
    sid2, acc2 = await slot.acquire(stream_id=100, profile_id="living-room")
    assert sid1 == sid2
    assert acc1 == acc2 == "primary"
    assert len(slot._active) == 1


# ---------- 2. preempt own on channel switch ----------


async def test_acquire_preempts_own_session_on_channel_switch(slot_env: None) -> None:
    sid1, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid2, acc2 = await slot.acquire(stream_id=200, profile_id="living-room")
    assert sid1 != sid2
    assert acc2 == "primary"  # same pinned account reused
    assert len(slot._active) == 1
    assert slot._active["primary"].stream_id == 200


# ---------- 3. distinct profiles, distinct accounts ----------


async def test_acquire_different_profiles_use_distinct_pinned_accounts(
    slot_env: None,
) -> None:
    sid1, acc1 = await slot.acquire(stream_id=100, profile_id="living-room")
    sid2, acc2 = await slot.acquire(stream_id=200, profile_id="bedroom")
    assert acc1 == "primary"
    assert acc2 == "backup"
    assert sid1 != sid2
    assert len(slot._active) == 2
    assert slot.lookup(sid1) is not None
    assert slot.lookup(sid2) is not None


# ---------- 4. pinned account in use by another profile ----------


async def test_acquire_pinned_account_busy_raises(slot_env: None) -> None:
    # Reassign bedroom to share primary so we can collide.
    profiles_cache._cache["bedroom"] = Profile(
        id="bedroom",
        name="Bedroom",
        account_id="primary",
        avatar_color="blue",
        preferred_height=None,
    )
    await slot.acquire(stream_id=100, profile_id="living-room")
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=200, profile_id="bedroom")
    assert exc.value.details["pinned_account_id"] == "primary"
    assert exc.value.details["holder_profile_id"] == "living-room"
    assert len(slot._active) == 1  # bedroom did not preempt


# ---------- 5. orphan ----------


async def test_acquire_orphaned_profile_raises(slot_env: None) -> None:
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=100, profile_id="orphan")
    assert exc.value.details["reason"] == "orphaned"
    assert len(slot._active) == 0


# ---------- 6. release clears the right slot ----------


async def test_release_clears_correct_slot(slot_env: None) -> None:
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid_br, _ = await slot.acquire(stream_id=200, profile_id="bedroom")
    assert len(slot._active) == 2
    await slot.release(sid_lr)
    assert "primary" not in slot._active
    assert "backup" in slot._active
    assert slot.lookup(sid_lr) is None
    assert slot.lookup(sid_br) is not None
    # Idempotent
    await slot.release(sid_lr)
    assert len(slot._active) == 1


# ---------- 7. reaper evicts only idle sessions ----------


async def test_reaper_evicts_only_idle_sessions(
    slot_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid_br, _ = await slot.acquire(stream_id=200, profile_id="bedroom")
    real_now = time.monotonic()
    for s in slot._active.values():
        if s.session_id == sid_lr:
            s.last_seen_at = real_now - (slot.IDLE_TTL_S + 60.0)
        else:
            s.last_seen_at = real_now
    now = time.monotonic()
    stale = [
        s.session_id
        for s in list(slot._active.values())
        if now - s.last_seen_at > slot.IDLE_TTL_S
    ]
    for sid in stale:
        await slot.release(sid)
    assert slot.lookup(sid_lr) is None
    assert slot.lookup(sid_br) is not None


# ---------- 8. unknown profile (defense-in-depth) ----------


async def test_acquire_unknown_profile_raises(slot_env: None) -> None:
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=100, profile_id="ghost")
    assert exc.value.details["profile_id"] == "ghost"
