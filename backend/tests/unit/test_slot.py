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
    slot.reset_circuits_for_tests()
    yield
    slot.reset_for_tests()
    slot.reset_circuits_for_tests()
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


# ---------- 4. pool fallback: preferred busy → fall back to other ----------


async def test_acquire_preferred_busy_falls_back_to_other_account(
    slot_env: None,
) -> None:
    """Pool semantics: when bedroom's preferred (backup) is occupied by
    living-room's stream, bedroom transparently leases the other free
    account (primary) instead of being blocked."""
    # Force both profiles to prefer "backup" so leasing collides.
    profiles_cache._cache["bedroom"] = Profile(
        id="bedroom",
        name="Bedroom",
        account_id="backup",
        avatar_color="blue",
        preferred_height=None,
    )
    profiles_cache._cache["living-room"] = Profile(
        id="living-room",
        name="Living Room",
        account_id="backup",
        avatar_color="red",
        preferred_height=None,
    )
    sid1, acc1 = await slot.acquire(stream_id=100, profile_id="living-room")
    sid2, acc2 = await slot.acquire(stream_id=200, profile_id="bedroom")
    assert acc1 == "backup"
    assert acc2 == "primary"  # fell back to the other configured account
    assert sid1 != sid2
    assert len(slot._active) == 2


async def test_acquire_cross_profile_preempts_held_preferred(slot_env: None) -> None:
    """When the preferred account is held by another profile and no
    fallback is free, the new profile preempts (last profile wins).

    Blocking for idle_timeout (~5 min) was the 2026-07-16 APK bug:
    bedroom saw "You're already watching another channel" while a
    zombie default session held primary.
    """
    profiles_cache._cache["bedroom"] = Profile(
        id="bedroom",
        name="Bedroom",
        account_id="primary",
        avatar_color="blue",
        preferred_height=None,
    )
    profiles_cache._cache["spare"] = Profile(
        id="spare",
        name="Spare",
        account_id="primary",
        avatar_color="emerald",
        preferred_height=None,
    )
    sid_lr, acc_lr = await slot.acquire(stream_id=100, profile_id="living-room")
    assert acc_lr == "primary"
    sid_br, acc_br = await slot.acquire(stream_id=200, profile_id="bedroom")
    assert acc_br == "backup"
    # Both accounts held. spare prefers primary → preempt living-room.
    sid_sp, acc_sp = await slot.acquire(stream_id=300, profile_id="spare")
    assert acc_sp == "primary"
    assert sid_sp != sid_lr
    assert "primary" in slot._active
    assert slot._active["primary"].profile_id == "spare"
    assert slot._active["primary"].stream_id == 300
    # backup still held by bedroom
    assert slot._active["backup"].profile_id == "bedroom"


async def test_acquire_pool_exhausted_when_preferred_cooling(
    slot_env: None,
) -> None:
    """Pool exhausts only when preferred is cooling AND every fallback
    is held — not when preferred is merely held by another profile."""
    profiles_cache._cache["bedroom"] = Profile(
        id="bedroom",
        name="Bedroom",
        account_id="backup",
        avatar_color="blue",
        preferred_height=None,
    )
    profiles_cache._cache["spare"] = Profile(
        id="spare",
        name="Spare",
        account_id="primary",
        avatar_color="emerald",
        preferred_height=None,
    )
    # Hold backup with bedroom; open primary's circuit so spare can't lease it.
    await slot.acquire(stream_id=200, profile_id="bedroom")
    for _ in range(5):
        slot.report_upstream_458("primary")
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=300, profile_id="spare")
    assert exc.value.details["reason"] == "pool_exhausted"


async def test_acquire_preferred_circuit_open_falls_back(slot_env: None) -> None:
    """When the preferred account's 458 circuit is open, the pool
    silently leases the other free account — short-circuiting the
    "wait for decay" Reconnecting UI."""
    # Open primary's circuit by tripping it consecutively.
    for _ in range(5):
        slot.report_upstream_458("primary")
    is_open, _ = slot.is_account_circuit_open("primary")
    assert is_open, "test setup: primary's circuit should be open"

    sid, acc = await slot.acquire(stream_id=100, profile_id="living-room")
    assert acc == "backup"  # fell back, even though primary has no holder
    assert sid in {s.session_id for s in slot._active.values()}
    assert len(slot._active) == 1


# ---------- 5. orphan ----------


async def test_acquire_orphaned_profile_raises(slot_env: None) -> None:
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=100, profile_id="orphan")
    assert exc.value.details["reason"] == "orphaned"
    assert len(slot._active) == 0


# ---------- 6. release is soft — slot stays in pool for grace window ----------


async def test_release_soft_marks_session_abandoned(slot_env: None) -> None:
    """release() is soft — the slot stays in the pool with abandoned_at
    set, letting a quick re-acquire reuse the same session_id (the
    iOS PWA suspend/resume case). Hard cleanup is the reaper's job.
    """
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid_br, _ = await slot.acquire(stream_id=200, profile_id="bedroom")
    assert len(slot._active) == 2

    await slot.release(sid_lr)
    # Still in pool, but marked abandoned
    assert "primary" in slot._active
    assert slot._active["primary"].abandoned_at > 0.0
    assert "backup" in slot._active
    assert slot._active["backup"].abandoned_at == 0.0

    # Lookup still finds a soft-released session (so in-flight segment
    # requests for the old session_id continue to resolve until the
    # reaper hard-frees the slot).
    assert slot.lookup(sid_lr) is not None
    assert slot.lookup(sid_br) is not None

    # Idempotent — a second release on an already-abandoned session
    # is a no-op (doesn't reset the abandon clock).
    first_abandon = slot._active["primary"].abandoned_at
    await slot.release(sid_lr)
    assert slot._active["primary"].abandoned_at == first_abandon


async def test_reacquire_within_grace_reuses_session(slot_env: None) -> None:
    """A re-acquire for the same (profile, stream) inside the abandon
    grace window hands back the same session_id — preventing the
    duplicate provider-auth call that races the still-decaying old
    session into a 458 cascade.
    """
    sid1, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    await slot.release(sid1)
    sid2, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    assert sid1 == sid2
    assert slot._active["primary"].abandoned_at == 0.0


async def test_hard_release_actually_removes(slot_env: None) -> None:
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    await slot._hard_release(sid_lr, reason="test")
    assert "primary" not in slot._active
    assert slot.lookup(sid_lr) is None


# ---------- 7. reaper hard-releases idle and abandon-expired sessions ----------


async def test_reaper_hard_releases_idle_sessions(slot_env: None) -> None:
    """Idle-too-long sessions (no segment activity past IDLE_TTL_S)
    are hard-released by the reaper. Active sessions stay put.
    """
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid_br, _ = await slot.acquire(stream_id=200, profile_id="bedroom")
    real_now = time.monotonic()
    for s in slot._active.values():
        if s.session_id == sid_lr:
            s.last_seen_at = real_now - (slot.IDLE_TTL_S + 60.0)
        else:
            s.last_seen_at = real_now
    # Simulate one reaper pass — same shape as _reap_loop's body.
    now = time.monotonic()
    for s in list(slot._active.values()):
        if now - s.last_seen_at > slot.IDLE_TTL_S:
            await slot._hard_release(s.session_id, reason="idle_timeout")
    assert slot.lookup(sid_lr) is None
    assert slot.lookup(sid_br) is not None


async def test_reaper_hard_releases_abandon_expired_sessions(
    slot_env: None,
) -> None:
    """Soft-released sessions whose grace window has elapsed are
    hard-freed by the reaper. Soft-released sessions still inside
    the grace window stay put (so a re-acquire can reuse them).
    """
    sid_lr, _ = await slot.acquire(stream_id=100, profile_id="living-room")
    sid_br, _ = await slot.acquire(stream_id=200, profile_id="bedroom")
    await slot.release(sid_lr)
    await slot.release(sid_br)
    # Backdate one abandon timestamp past the grace window.
    slot._active["primary"].abandoned_at = (
        time.monotonic() - slot._ABANDON_TTL_S - 5.0
    )
    now = time.monotonic()
    for s in list(slot._active.values()):
        if s.abandoned_at > 0 and now - s.abandoned_at > slot._ABANDON_TTL_S:
            await slot._hard_release(s.session_id, reason="abandon_grace_expired")
    assert slot.lookup(sid_lr) is None
    assert slot.lookup(sid_br) is not None  # still in grace


# ---------- 8. unknown profile (defense-in-depth) ----------


async def test_acquire_unknown_profile_raises(slot_env: None) -> None:
    with pytest.raises(IPTVSlotBusy) as exc:
        await slot.acquire(stream_id=100, profile_id="ghost")
    assert exc.value.details["profile_id"] == "ghost"


# ---------- 9. account circuit breaker ----------


async def test_circuit_opens_after_threshold_consecutive_458s(
    slot_env: None,
) -> None:
    """N consecutive 458s open the circuit. Threshold-minus-one is
    NOT enough; one extra 458 trips it.
    """
    slot.reset_circuits_for_tests()
    # Below threshold — circuit stays closed.
    for _ in range(slot._CIRCUIT_OPEN_THRESHOLD - 1):
        slot.report_upstream_458("primary")
    is_open, _ = slot.is_account_circuit_open("primary")
    assert is_open is False
    # One more — opens.
    slot.report_upstream_458("primary")
    is_open, retry_after = slot.is_account_circuit_open("primary")
    assert is_open is True
    assert 0.0 < retry_after <= slot._CIRCUIT_OPEN_S


async def test_circuit_resets_on_non_458_outcome(slot_env: None) -> None:
    """A single non-458 outcome clears the consecutive-458 counter
    AND any open state. The next 458 starts the count from 1.
    """
    slot.reset_circuits_for_tests()
    for _ in range(slot._CIRCUIT_OPEN_THRESHOLD):
        slot.report_upstream_458("primary")
    assert slot.is_account_circuit_open("primary")[0] is True
    # Success (or any non-458 outcome) wipes the slate.
    slot.report_upstream_ok("primary")
    assert slot.is_account_circuit_open("primary")[0] is False
    # And the counter is back to zero — one more 458 alone isn't enough
    # to re-open.
    slot.report_upstream_458("primary")
    assert slot.is_account_circuit_open("primary")[0] is False


async def test_circuit_auto_closes_after_window(slot_env: None) -> None:
    """When the open window elapses, is_account_circuit_open clears
    the state so the next call gets a fresh consecutive-458 budget.
    Without this, the counter would still be at threshold and a
    single new 458 would immediately re-open the circuit — defeating
    the "give the provider one probe call after recovery" semantics.
    """
    slot.reset_circuits_for_tests()
    for _ in range(slot._CIRCUIT_OPEN_THRESHOLD):
        slot.report_upstream_458("primary")
    assert slot.is_account_circuit_open("primary")[0] is True
    # Backdate the open_until so the window has elapsed. State now
    # carries last_458_at too — preserve it through the test
    # surgery so the post-458 grace behavior is realistic.
    count, _, last_458_at = slot._account_circuits["primary"]
    slot._account_circuits["primary"] = (count, time.monotonic() - 1.0, last_458_at)
    # Next strict-circuit check auto-clears the OPEN marker and
    # resets the consecutive-458 counter (gives the provider a fresh
    # probe call — one new 458 won't immediately re-trip the
    # circuit).
    assert slot.is_account_circuit_open("primary")[0] is False
    # Consecutive count is back to 0 — a fresh 458 doesn't re-open
    # the strict circuit (still need 3 in a row).
    count_after, open_after, _ = slot._account_circuits["primary"]
    assert count_after == 0
    assert open_after == 0.0
    slot.report_upstream_458("primary")
    assert slot.is_account_circuit_open("primary")[0] is False


async def test_circuits_are_per_account(slot_env: None) -> None:
    """Account A's storm doesn't open account B's circuit. Critical
    for the 2-account / 2-TV deployment: a bad-quarter for the
    primary account must not interrupt the bedroom's stream.
    """
    slot.reset_circuits_for_tests()
    for _ in range(slot._CIRCUIT_OPEN_THRESHOLD):
        slot.report_upstream_458("primary")
    assert slot.is_account_circuit_open("primary")[0] is True
    assert slot.is_account_circuit_open("backup")[0] is False
