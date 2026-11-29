"""Regression tests for the 2026-07-19 abandon-reap buffering loop.

On the Android TV APK the native player covers the webview; the
webview's hidden-tab handler fires the release beacon ~5s into
playback, and the reaper hard-killed the session 30s later while the
native player was actively pulling segments — a ~40s die/re-acquire/
rebuffer loop perceived as heavy buffering.

Fix under test: ``slot.resume_on_segment_delivery`` cancels a pending
abandon-reap (segment consumption proves active playback), while the
sticky ``released_by_client`` flag keeps cross-device takeover
semantics intact.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from app.cache.factory import set_cache
from app.cache.memory import MemoryCache
from app.config import reset_settings_cache
from app.iptv import slot
from app.profiles import cache as profiles_cache
from app.profiles.cache import Profile


@pytest.fixture
async def slot_env(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    set_cache(MemoryCache())
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1"}]',
    )
    reset_settings_cache()
    profiles_cache.clear_for_tests()
    profiles_cache._cache.update(
        {
            "bedroom": Profile(
                id="bedroom",
                name="Bedroom",
                account_id="primary",
                avatar_color="blue",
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


@pytest.mark.anyio
async def test_segment_delivery_cancels_pending_abandon(slot_env: None) -> None:
    sid, _ = await slot.acquire(stream_id=100, profile_id="bedroom")
    await slot.release(sid)
    bound = slot.lookup(sid)
    assert bound is not None
    assert bound.abandoned_at > 0.0
    assert bound.released_by_client is True

    slot.resume_on_segment_delivery(sid)

    bound = slot.lookup(sid)
    assert bound is not None
    assert bound.abandoned_at == 0.0, "segment delivery must cancel the reap"
    assert bound.released_by_client is True, (
        "released_by_client must stay sticky so cross-device takeover "
        "still bypasses refuse-on-active"
    )


@pytest.mark.anyio
async def test_resume_on_unreleased_session_is_noop(slot_env: None) -> None:
    sid, _ = await slot.acquire(stream_id=100, profile_id="bedroom")
    slot.resume_on_segment_delivery(sid)
    bound = slot.lookup(sid)
    assert bound is not None
    assert bound.abandoned_at == 0.0
    assert bound.released_by_client is False


@pytest.mark.anyio
async def test_acquire_resume_clears_released_flag(slot_env: None) -> None:
    sid, _ = await slot.acquire(stream_id=100, profile_id="bedroom")
    await slot.release(sid)
    # Same (profile, stream) re-acquire inside the grace window resumes
    # the same session — an explicit fresh claim.
    sid2, _ = await slot.acquire(stream_id=100, profile_id="bedroom")
    assert sid2 == sid
    bound = slot.lookup(sid)
    assert bound is not None
    assert bound.abandoned_at == 0.0
    assert bound.released_by_client is False
