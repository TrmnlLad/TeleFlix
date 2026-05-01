"""Multi-account slot pool for the Xtream provider (Bigplans2 §3, §4.2 +
Bigplans4 §4.5 calibration: profiles read from the in-memory cache
instead of env JSON).

Quick model:

  * The pool holds ``settings.accounts`` (1+ Xtream credential sets).
  * Each ``Account`` allows ``max_concurrent`` simultaneous live streams
    (almost always 1 for retail Xtream resellers).
  * A ``Profile`` is one TV / household identity. Bigplans4 makes
    profiles strictly pinned: every profile has a non-null
    ``account_id`` OR is "orphaned" (account removed from env, awaiting
    reassignment via the picker). The slot manager raises
    ``IPTVSlotBusy`` for orphaned profiles with a clear message.
  * ``_active`` is a dict keyed by ``account_id`` — at any moment we
    know which account is busy on which (profile, stream).

The slot release contract is load-bearing: the frontend's sendBeacon on
unmount + the idle reaper here together guarantee no leaked upstream
slot. Don't break the (acquire → release/reaper → free for next acquire)
cycle.

No upstream ``active_cons`` pre-check — empirically that probe lags our
release by 30-90s on this provider, manufacturing false 409s on rapid
channel-switching. Cross-device conflicts surface only via real provider
rejections (403/429) on the m3u8 fetch itself, translated to
``IPTVSlotBusyUpstream`` by the stream-proxy handler.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass

from app.cache.factory import get_cache
from app.errors import IPTVSlotBusy
from app.iptv import prefetch as iptv_prefetch
from app.logging_config import get_logger
from app.profiles import cache as profiles_cache

log = get_logger(__name__)

IDLE_TTL_S = 300.0
REAPER_INTERVAL_S = 60.0


@dataclass(slots=True)
class ActiveStream:
    session_id: str
    account_id: str
    profile_id: str
    stream_id: int
    opened_at: float
    last_seen_at: float


_lock = asyncio.Lock()
_active: dict[str, ActiveStream] = {}
_reaper_task: asyncio.Task[None] | None = None


def _redact(sid: str) -> str:
    return sid[:8]


def _find_session_for_profile(profile_id: str) -> ActiveStream | None:
    for s in _active.values():
        if s.profile_id == profile_id:
            return s
    return None


async def _evict(s: ActiveStream) -> None:
    """Drop ``s`` from ``_active`` and clear its session cache so any
    in-flight segment fetches from the displaced player return 410 fast.
    Logs ``iptv_slot_preempted``.

    Caller must hold ``_lock``.
    """
    _active.pop(s.account_id, None)
    await get_cache().delete(f"iptv:session:{s.session_id}")
    await iptv_prefetch.drop_prefetcher(s.session_id)
    log.info(
        "iptv_slot_preempted",
        iptv_session_id=_redact(s.session_id),
        iptv_stream_id=s.stream_id,
        iptv_account_id=s.account_id,
        iptv_profile_id=s.profile_id,
        duration_s=round(time.monotonic() - s.opened_at, 1),
    )


async def _lease_account(profile_id: str) -> str:
    """Pick the strictly-pinned account for ``profile_id``, or raise
    ``IPTVSlotBusy``.

    Bigplans4 commits to strict pinning — every profile has either a
    real ``account_id`` (pin) or ``None`` (orphaned). The unpinned-LRU
    branch from Bigplans2 is gone.

    Caller must hold ``_lock``.
    """
    profile = profiles_cache.get(profile_id)
    if profile is None:
        # require_profile validates this upstream; defense-in-depth here.
        raise IPTVSlotBusy(
            f"Unknown profile {profile_id!r}",
            details={"profile_id": profile_id},
        )

    if profile.account_id is None:
        raise IPTVSlotBusy(
            "Profile is orphaned — open the picker and reassign an account.",
            details={"profile_id": profile_id, "reason": "orphaned"},
        )

    if profile.account_id in _active:
        holder = _active[profile.account_id]
        if holder.profile_id == profile_id:
            # Defensive — this branch is unreachable because the caller
            # routes "same profile" via _find_session_for_profile first.
            return profile.account_id
        raise IPTVSlotBusy(
            "Pinned account is in use by another profile",
            details={
                "profile_id": profile_id,
                "pinned_account_id": profile.account_id,
                "holder_profile_id": holder.profile_id,
            },
        )

    return profile.account_id


async def acquire(stream_id: int, profile_id: str) -> tuple[str, str]:
    """Acquire (or refresh) a slot for ``(profile_id, stream_id)``.

    Returns ``(session_id, account_id)``. The ``account_id`` is the
    pooled credential set bound to this session for its lifetime; the
    segment proxy reads it from the session cache to know which
    credentials to use upstream.

    Acquisition rules (in order, see Bigplans2 §3.4 + Bigplans4 strict
    pinning):
      1. Same profile + same stream → return existing session
         (idempotent — HLS manifest re-fetch path).
      2. Same profile + different stream → preempt own session and
         reuse the same account (channel switch on this TV).
      3. Different profile → use the profile's pinned account. Raises
         ``IPTVSlotBusy`` if the pinned account is held by another
         profile, OR if the profile is orphaned.
    """
    async with _lock:
        existing = _find_session_for_profile(profile_id)
        if existing is not None and existing.stream_id == stream_id:
            existing.last_seen_at = time.monotonic()
            return existing.session_id, existing.account_id

        if existing is not None:
            account_id = existing.account_id
            await _evict(existing)
        else:
            account_id = await _lease_account(profile_id)

        sid = uuid.uuid4().hex
        now = time.monotonic()
        _active[account_id] = ActiveStream(
            session_id=sid,
            account_id=account_id,
            profile_id=profile_id,
            stream_id=stream_id,
            opened_at=now,
            last_seen_at=now,
        )
        log.info(
            "iptv_slot_acquired",
            iptv_session_id=_redact(sid),
            iptv_stream_id=stream_id,
            iptv_account_id=account_id,
            iptv_profile_id=profile_id,
        )
        return sid, account_id


async def release(session_id: str) -> None:
    """Idempotent: clear whichever slot matches ``session_id``."""
    async with _lock:
        for s in list(_active.values()):
            if s.session_id == session_id:
                del _active[s.account_id]
                log.info(
                    "iptv_slot_released",
                    iptv_session_id=_redact(session_id),
                    iptv_stream_id=s.stream_id,
                    iptv_account_id=s.account_id,
                    iptv_profile_id=s.profile_id,
                    duration_s=round(time.monotonic() - s.opened_at, 1),
                )
                # Drop the prefetcher outside the slot lock — it owns
                # its own asyncio.Lock and we don't want lock-order
                # bugs. drop_prefetcher itself is idempotent.
                break
        else:
            return
    await iptv_prefetch.drop_prefetcher(session_id)


def touch(session_id: str) -> None:
    """Update ``last_seen_at`` on segment activity. No lock — at most one
    entry can match, and racy timestamps are fine.
    """
    for s in _active.values():
        if s.session_id == session_id:
            s.last_seen_at = time.monotonic()
            return


def lookup(session_id: str) -> ActiveStream | None:
    for s in _active.values():
        if s.session_id == session_id:
            return s
    return None


async def _reap_loop() -> None:
    """Per-account staleness — one TV idling 5min doesn't touch another
    TV's active session.
    """
    while True:
        try:
            await asyncio.sleep(REAPER_INTERVAL_S)
        except asyncio.CancelledError:
            return
        now = time.monotonic()
        stale = [
            (s.session_id, now - s.last_seen_at)
            for s in list(_active.values())
            if now - s.last_seen_at > IDLE_TTL_S
        ]
        for sid, idle_s in stale:
            log.warning(
                "iptv_slot_reaped",
                iptv_session_id=_redact(sid),
                idle_s=round(idle_s, 1),
            )
            await release(sid)


async def start_reaper() -> None:
    global _reaper_task
    if _reaper_task is None:
        _reaper_task = asyncio.create_task(_reap_loop(), name="iptv-slot-reaper")


async def stop_reaper() -> None:
    """Called from the FastAPI lifespan finally-block."""
    global _reaper_task
    if _reaper_task is not None:
        _reaper_task.cancel()
        try:
            await _reaper_task
        except (asyncio.CancelledError, Exception):
            pass
        _reaper_task = None
    _active.clear()
    iptv_prefetch.shutdown_all()


def reset_for_tests() -> None:
    _active.clear()
