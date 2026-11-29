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
from app.config import get_settings
from app.errors import IPTVSlotBusy
from app.iptv import prefetch as iptv_prefetch
from app.logging_config import get_logger
from app.profiles import cache as profiles_cache

log = get_logger(__name__)

IDLE_TTL_S = 300.0
REAPER_INTERVAL_S = 15.0

# Provider circuit breaker. The Xtream provider's per-account session
# counter decays only AFTER a quiet period of no auth-host activity.
# If hls.js / ExoPlayer / LivePage are all retrying concurrently
# during a 458 burst, every retry resets the decay timer at the
# provider — and the 458s persist far longer than they otherwise
# would. The fix is to stop making upstream auth calls for the
# account during a sustained 458 burst, let the counter decay
# naturally, then resume.
#
# Mechanics: per-account consecutive-458 counter. Reaches the
# threshold → circuit opens for `_CIRCUIT_OPEN_S`. While open, the
# proxy short-circuits without hitting upstream (raises
# IPTVSlotBusyUpstream immediately). Any non-458 outcome (success
# OR other failure) resets the counter — so a single 458 from a
# transient blip doesn't budge us toward opening, and a 458 followed
# by a 200 fully resets.
_CIRCUIT_OPEN_THRESHOLD = 3
_CIRCUIT_OPEN_S = 30.0

# Stale-serve cap. The proxy may serve a slightly-stale cached m3u8
# in response to a transient upstream failure (CDN hiccup, brief 458)
# so the player rides through invisibly. But beyond ~1 HLS target-
# duration the cached body lists segments the CDN has already evicted;
# hls.js diffs an identical m3u8 as "no new segments", stops fetching,
# its buffer drains, and the user sees the picture freeze on the last
# decoded frame. Two consecutive stale serves cover the realistic
# upstream-blip window (~12-24s) without crossing into the "stuck"
# UX. After the cap the proxy returns the real error so the player's
# NETWORK_ERROR + LivePage's auto-retry kick in.
_MAX_CONSECUTIVE_STALE_SERVES = 2

# Grace window after `slot.release` before we actually free the slot.
# The Xtream provider's session counter decays in ~30-60s after we stop
# hitting its auth host. If a client releases (sendBeacon on
# visibilitychange / pagehide / unmount) and then re-acquires the SAME
# (profile, stream) within that window — typical iOS PWA suspend/resume,
# screen-off→on, transient navigation, hot-reload — we want to hand back
# the SAME session_id instead of creating a fresh one. A fresh acquire
# while the previous session is still decaying at the provider is what
# the provider counts as max_connections+1, and what produces the
# infamous "sub is in use elsewhere" 458 cascade ~5-15s into the user's
# resumed playback. Bounded by `_ABANDON_TTL_S` — after which the
# reaper hard-releases unused abandoned slots.
_ABANDON_TTL_S = 30.0

# Cross-device behavior on a shared profile (e.g. iPhone web + smart-TV
# both selected "Living Room"). Two layers of protection:
#
# 1. REFUSE-ON-ACTIVE (primary, set 2026-05-21 after the cross-device
#    take-over bug surfaced). If a cross-device acquire would preempt
#    an existing session that's STILL ACTIVELY IN USE (had a segment
#    fetch within the last `_CROSS_DEVICE_ACTIVE_THRESHOLD_S`), refuse
#    the new acquire entirely. The new device gets a clear "currently
#    being watched on another device" error and never makes an upstream
#    call. The user can decide whether to stop the other device first.
#    This eliminates the original symptom — Device 3 took over Device
#    2, then Device 3's m3u8 fetch 458'd because the provider's session
#    counter still had Device 2's session decaying, and Device 3 ended
#    up black-screened.
#
# 2. PING-PONG LOCKOUT (secondary). If the existing session IS idle
#    (no recent activity, e.g. previous device crashed or backgrounded
#    past the beacon-release window), we allow the take-over but
#    record a lockout against the displaced IP so it can't immediately
#    take back if it suddenly recovers. Prevents the rapid back-and-
#    forth observed on the original (no-lockout) code.
#
# Same-device preempts (same client IP, different stream_id) are
# legitimate channel switches and skip BOTH checks — they always go
# through, no matter how recent the segment activity.
_CROSS_DEVICE_ACTIVE_THRESHOLD_S = 30.0
_PREEMPTION_LOCKOUT_S = 30.0


@dataclass(slots=True)
class PrewarmedFallback:
    """A fallback account's pre-authenticated m3u8 + CDN host, cached
    on the bound session for instant rotation without a cold-auth
    round-trip.

    Why this exists: when the bound account 458s and we rotate to the
    fallback, the rotation traditionally has to do a COLD auth call
    against the provider. That cold call can itself 458 because the
    provider's per-account transient often affects both accounts in
    the same window. By pre-warming the fallback's auth at acquire
    time (one extra provider call per session lifetime, fire-and-
    forget background task), rotation becomes a ~50ms swap to a
    primed token rather than a second cold-fetch round-trip during
    the worst possible moment.

    Single-use: consumed by the rotation path and cleared. The next
    rotation (rare) falls back to cold-fetch. Worth re-prewarming on
    every successful refresh if we want full-coverage; not done yet
    because one rotation per session is the realistic case.

    Freshness: prewarmed_at is the monotonic timestamp. The rotation
    consumer rejects entries older than `_PREWARM_MAX_AGE_S` (5min)
    since the signed segment tokens in the m3u8 body lose validity
    over time.
    """

    account_id: str
    cdn_host: str
    m3u8_body: bytes
    m3u8_ct: str
    prewarmed_at: float


_PREWARM_MAX_AGE_S = 300.0  # 5 minutes — generous, signed tokens are typically valid ~1hr
# Minimum gap between prewarm attempts (success or failure). Failed
# prewarms don't populate `prewarmed_fallback`, so without this guard
# the proxy's "is prewarm cached?" gate would re-fire prewarm on every
# m3u8 refresh during a placeholder cascade — generating its own
# provider call storm. 300s lines up with the prewarm max-age window;
# beyond 5min we'd want fresh state anyway.
_PREWARM_RETRY_COOLDOWN_S = 300.0


@dataclass(slots=True)
class ActiveStream:
    session_id: str
    account_id: str
    profile_id: str
    stream_id: int
    opened_at: float
    last_seen_at: float
    # IP address of the client that acquired this session. Used to
    # distinguish channel-switching (same IP) from cross-device
    # take-over (different IP) at preempt time. Empty string when the
    # caller didn't supply one — falls back to old "always preempt"
    # behavior for that case (backward compat).
    client_ip: str = ""
    # Last successfully-served m3u8 body + content-type for this
    # session. Read by the stream proxy when an upstream refresh
    # transient-fails (CDN keep-alive close, provider 458 during the
    # ~30-60s session-counter decay window). Serving stale keeps the
    # slot HELD — releasing and letting the player re-acquire makes a
    # fresh authenticated upstream call that the provider counts as a
    # new session, racing the decay and triggering the 458 cascade we
    # were chasing. Bounded by `max_age_s` in `last_m3u8()` so we
    # never feed the player a permanently-dead playlist. Cleared
    # naturally on slot release. Per-session, not a global cache.
    last_m3u8_body: bytes | None = None
    last_m3u8_ct: str = ""
    last_m3u8_at: float = 0.0
    # Monotonic timestamp of the last time THIS session served a real
    # (non-placeholder) playlist for its stream_id. Unlike
    # ``last_m3u8_*`` above, NOT cleared on account rotation or
    # abandon-resume — it answers a different question: "was this
    # CHANNEL demonstrably live moments ago?" (account-agnostic),
    # not "do we have a body that's still safe to re-serve?"
    # (account-bound — rotated sessions must not replay the old
    # account's segment URLs). Read by the stream proxy to refuse a
    # both-accounts-placeholder "channel offline" verdict for a
    # session that was visibly streaming recently — that combination
    # is the panel's over-connection-limit placeholder (served while
    # the expired-token session counter decays), not a genuine
    # off-air. Cannot vouch for a different channel by construction:
    # a channel switch always builds a fresh ActiveStream. Zero ==
    # never served on this session.
    last_good_m3u8_at: float = 0.0
    # How many consecutive stale-serves the proxy has done without a
    # fresh upstream success between them. Bounded by
    # `_MAX_CONSECUTIVE_STALE_SERVES`. The whole point of stale-serving
    # is to ride out 1-2 target-duration transients invisibly; if the
    # upstream keeps failing past that, hls.js sees the same m3u8 body
    # repeatedly, can't add new segments to its buffer, and eventually
    # stalls on the last frame (user-visible "stuck on the last 30s in
    # a loop" UX). After the cap, we surface the real error so the
    # player's refresh + LivePage's auto-retry kick in. Reset on every
    # successful fetch by `remember_last_m3u8`.
    consecutive_stale_serves: int = 0
    # Monotonic timestamp when the client called /iptv/stream/release for
    # this session. Non-zero == "soft-released": the slot is kept in the
    # pool for `_ABANDON_TTL_S` so a re-acquire from the same (profile,
    # stream) hands back the same session_id, avoiding a duplicate auth
    # call at the provider that would race the still-decaying old
    # session into a 458. Zero == actively held. The reaper hard-frees
    # any soft-released slot whose age exceeds the grace window.
    abandoned_at: float = 0.0
    # Sticky "the client said goodbye at least once" marker. Unlike
    # ``abandoned_at`` it survives a segment-delivery resurrect (see
    # ``resume_on_segment_delivery``): on the Android TV APK the native
    # player activity covers the webview, the webview's hidden-tab
    # release beacon fires ~5s into playback, and the session would be
    # abandon-reaped 30s later WHILE the native player was actively
    # pulling segments (observed 2026-07-19: sessions died every 39-66s
    # → constant re-acquire → rebuffer loop, perceived as "heavy
    # buffering"). The resurrect cancels the reap, but cross-device
    # takeover must still treat the session as fair game — the release,
    # however spurious for the native flow, is an honest signal that
    # the web layer relinquished its claim. Cleared on acquire-resume
    # (an explicit fresh claim).
    released_by_client: bool = False
    # Pre-warmed fallback account state (see PrewarmedFallback
    # docstring). Populated by the background prewarm task fired
    # after a successful initial m3u8 fetch; consumed and cleared by
    # `try_rotate_account`-followed-by-`_fetch_with_optional_rotation`
    # when rotation actually happens. None means no prewarm available
    # (either not yet warmed, expired, or never able to prewarm).
    prewarmed_fallback: "PrewarmedFallback | None" = None
    # Monotonic timestamp of the most recent prewarm attempt
    # (success OR failure). The proxy's prewarm gate consults this
    # — if we tried in the last `_PREWARM_RETRY_COOLDOWN_S` seconds,
    # don't try again. Without this, a failing prewarm (e.g. the
    # other account is also in a placeholder cascade) would keep
    # retrying on every m3u8 refresh (~6-10s cadence), burning
    # provider auth calls and worsening the cascade. Tracked
    # SEPARATELY from prewarmed_fallback so a failed attempt still
    # rate-limits the next attempt; only a success populates
    # prewarmed_fallback.
    prewarm_last_attempt_at: float = 0.0
    # CDN m3u8 URL cache (full URL with the provider's signed token
    # in the path/query). Set after a successful 302→CDN auth flow;
    # subsequent m3u8 refreshes for this session fetch the cached URL
    # DIRECTLY, skipping the auth host. Saves one ~100-300ms HTTP
    # round-trip per refresh AND removes one overlap point where
    # parallel coroutines could fire two concurrent auth calls on the
    # same account (max_connections=1 → 458). The token in the URL is
    # provider-signed and typically valid for 30-60min — invalidated
    # when a CDN fetch starts returning 4xx (token expired) so the
    # next refresh re-auths cleanly.
    cached_cdn_m3u8_url: str | None = None
    cached_cdn_m3u8_at: float = 0.0
    # Consecutive segment-proxy failures (timeout / upstream 5xx) for
    # this session. When the streak hits the proxy's cap we invalidate
    # the cached CDN URL and return 410 so the player re-acquires
    # instead of sitting on a black screen with a valid-looking m3u8.
    segment_fail_streak: int = 0


# CDN cache TTL — refresh the URL via a fresh auth call before this
# elapses to stay well ahead of token expiry. Empirically provider
# tokens last 30-60min; 3600s (1hr) matches the upper bound so the
# CDN URL is never evicted while the token is still valid.
_CDN_M3U8_CACHE_TTL_S = 3600.0


_lock = asyncio.Lock()
# Per-profile cross-device preempt lockout: profile_id → (displaced
# client IP, expires_at monotonic). The displaced IP is locked out
# from re-acquiring this profile's slot until expires_at. Cleared on
# clean release or expiry. See _PREEMPTION_LOCKOUT_S docstring above.
_recent_preemptions: dict[str, tuple[str, float]] = {}
_active: dict[str, ActiveStream] = {}
_reaper_task: asyncio.Task[None] | None = None

# Per-account state: (consecutive_458_count, open_until_monotonic,
# last_458_at_monotonic). See `_CIRCUIT_OPEN_S` + `_POST_458_GRACE_S`.
#
#   * ``count`` — number of consecutive 458s; trips the strict
#     circuit when it reaches `_CIRCUIT_OPEN_THRESHOLD`.
#   * ``open_until`` — monotonic deadline for the strict circuit;
#     0.0 when closed.
#   * ``last_458_at`` — monotonic timestamp of the most recent 458,
#     INCLUDING rotation-attempt 458s that don't increment the count.
#     `is_account_in_cooldown` reports the account as cooling for
#     `_POST_458_GRACE_S` seconds after this timestamp, even if the
#     strict circuit isn't open. This catches the "single 458, still
#     in provider's per-account decay window" case that the strict
#     3-strikes check would otherwise miss.
_account_circuits: dict[str, tuple[int, float, float]] = {}
# Consecutive provider session-limit rejections (403/429/458 on the
# bound account). Drives exponential backoff so a 30s retry loop
# cannot hammer the provider forever — each failed probe extends the
# quiet window (30→60→90→120s cap). Cleared on any upstream success.
_account_limit_streak: dict[str, int] = {}
# Hard floor between ANY provider auth attempts per account — even a
# "successful" probe resets the provider's session counter. Prevents
# acquire retries + metadata + stale-refresh from stacking auth calls
# inside the decay window (2026-07-05 rate-limit storm).
_last_auth_attempt_at: dict[str, float] = {}
_MIN_AUTH_GAP_S = 3.0
# Per-session rate limit for proactive auth refresh on prolonged stale
# HLS manifest polls (see iptv_stream_proxy._maybe_refresh_stale_hls_poll).
_last_stale_auth_refresh_at: dict[str, float] = {}

# How long after a single 458 we still consider the account "cooling
# down" for ROTATION CANDIDACY and CHANNEL-MISSING transient-surface
# purposes. NOT the strict circuit-open window (that requires 3
# consecutive 458s and is _CIRCUIT_OPEN_S long). Matches the
# provider's empirically-observed per-account session-counter decay
# window — retrying any sooner just resets the decay timer and
# extends the cooldown further. Used by `is_account_in_cooldown`.
# Real 458/403 grace — grows with streak via session_limit_backoff_s.
_POST_458_GRACE_S = 25.0
# Placeholder-only (black.ts) soft pressure: short quiet window, no
# streak bump. Provider often clears in ~10-15s when active_cons=0.
_PLACEHOLDER_PRESSURE_GRACE_S = 12.0
# Public alias for the stream proxy / frontend retry window.
PROVIDER_SESSION_DECAY_S = _POST_458_GRACE_S
_SESSION_LIMIT_BACKOFF_CAP_S = 120.0


def session_limit_backoff_s(account_id: str) -> float:
    """Quiet window before the next upstream auth attempt after a
    session-limit rejection. Grows with consecutive failures."""
    streak = _account_limit_streak.get(account_id, 1)
    return min(PROVIDER_SESSION_DECAY_S * streak, _SESSION_LIMIT_BACKOFF_CAP_S)


def projected_session_limit_backoff_s(account_id: str) -> float:
    """Backoff the NEXT 403/458 would impose (current streak + 1)."""
    streak = _account_limit_streak.get(account_id, 0) + 1
    return min(PROVIDER_SESSION_DECAY_S * streak, _SESSION_LIMIT_BACKOFF_CAP_S)


def limit_streak(account_id: str) -> int:
    return _account_limit_streak.get(account_id, 0)


def auth_throttle_remaining(account_id: str) -> float:
    """Seconds until this account may auth against the provider again."""
    last = _last_auth_attempt_at.get(account_id, 0.0)
    if last <= 0.0:
        return 0.0
    return max(0.0, _MIN_AUTH_GAP_S - (time.monotonic() - last))


def record_auth_attempt(account_id: str) -> None:
    _last_auth_attempt_at[account_id] = time.monotonic()


def note_session_pressure(account_id: str) -> None:
    """Placeholder / soft over-limit signal without a real 458. Extends
    the quiet window via ``last_458_at`` but does NOT bump the exponential
    limit streak — synthetic 458s were locking users out for 60-120s."""
    count, open_until, _ = _account_circuits.get(account_id, (0, 0.0, 0.0))
    _account_circuits[account_id] = (count, open_until, time.monotonic())


def clear_account_pressure(account_id: str) -> None:
    """Admin recovery: drop cooldown/streak so the next acquire is clean."""
    _account_circuits.pop(account_id, None)
    _account_limit_streak.pop(account_id, None)
    _last_auth_attempt_at.pop(account_id, None)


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


async def _lease_account(profile_id: str) -> tuple[str, ActiveStream | None]:
    """Pick an account for ``profile_id`` from the pool, or raise
    ``IPTVSlotBusy``.

    Pool semantics (the post-strict-pinning model). ``profile.account_id``
    is now a PREFERENCE, not an exclusive lock:

      1. Try the profile's preferred account first. If it's not held in
         ``_active`` and its 458 circuit isn't open → lease it.
      2. Otherwise, try every other configured account in env order.
         The first one that's also free + circuit-closed wins.
      3. If every account is held or in cooldown → raise
         ``IPTVSlotBusy`` with reason ``pool_exhausted``.

    ABANDONED-SLOT PREEMPTION (2026-06-25): before raising pool_exhausted,
    any account held by an abandoned session (soft-released, within the
    30s grace window) is silently evicted and leased to the caller. The
    original holder explicitly released the slot; keeping it reserved for
    30s was meant to benefit the SAME (profile, stream) re-acquire, not
    to block other profiles from starting. Without this fix, switching
    from profile A (Living Room) to profile B (Bedroom) within the 30s
    abandon window gets a false "credentials in use" error.

    Rationale: the provider's hard constraint is one concurrent session
    per account. Two profiles still can't share a single account at the
    same moment. But when ``primary`` is 458'ing decay and ``backup`` is
    idle, the old "strict pinning" model made the default-profile user
    wait — even though backup had a free seat that would have served the
    stream immediately. The pool short-circuits that wait by silently
    leasing the fallback.

    Orphaned profiles (``profile.account_id is None``) still raise — they
    need explicit operator reassignment via the picker before any lease
    can happen.

    Caller must hold ``_lock``.
    """
    profile = profiles_cache.get(profile_id)
    if profile is None:
        raise IPTVSlotBusy(
            f"Unknown profile {profile_id!r}",
            details={"profile_id": profile_id},
        )

    preferred = profile.account_id
    if preferred is None:
        raise IPTVSlotBusy(
            "Profile is orphaned — open the picker and reassign an account.",
            details={"profile_id": profile_id, "reason": "orphaned"},
        )

    # Try preferred first.
    if preferred not in _active and not is_account_in_cooldown(preferred)[0]:
        return preferred, None

    # Pool fallback: iterate configured accounts in env order, skipping
    # preferred (already tried), any account currently held by another
    # session, and any account whose circuit is open (still cooling down
    # from a recent 458 burst).
    settings = get_settings()
    for candidate in settings.accounts:
        if candidate.id == preferred:
            continue
        if candidate.id in _active:
            continue
        if is_account_in_cooldown(candidate.id)[0]:
            continue
        log.info(
            "iptv_account_pool_fallback",
            iptv_profile_id=profile_id,
            preferred_account_id=preferred,
            fallback_account_id=candidate.id,
            reason=(
                "preferred_circuit_open"
                if is_account_in_cooldown(preferred)[0]
                else "preferred_busy"
            ),
        )
        return candidate.id, None

    # Before raising pool_exhausted, check if the busy account's session
    # is abandoned (soft-released). If so, preempt it — the original
    # holder explicitly released the slot; keeping it reserved for
    # 30s was meant to benefit the SAME (profile, stream) re-acquire, not
    # to block other profiles from starting. Without this fix, switching
    # from profile A (Living Room) to profile B (Bedroom) within the 30s
    # abandon window gets a false "credentials in use" error.
    for busy_id, holder in list(_active.items()):
        if holder.abandoned_at > 0.0:
            _active.pop(busy_id, None)
            # Clean up the old session's cache and prefetcher — same as
            # `_evict()` does. The abandoned holder still holds session
            # state that would otherwise leak (segment fetches resolving
            # against stale prefetch ring entries, session cache entries
            # pointing to a dead slot).
            await get_cache().delete(f"iptv:session:{holder.session_id}")
            await iptv_prefetch.drop_prefetcher(holder.session_id)
            log.info(
                "iptv_abandoned_slot_preempted",
                iptv_account_id=busy_id,
                iptv_profile_id=holder.profile_id,
                iptv_session_id=_redact(holder.session_id),
                abandoned_age_s=round(time.monotonic() - holder.abandoned_at, 1),
                new_profile_id=profile_id,
            )
            return busy_id, None

    # CROSS-PROFILE PREEMPT (2026-07-16): with a single account (or every
    # fallback busy), two profiles literally cannot both stream. Blocking
    # the second profile for idle_timeout (~5 min) surfaces as the false
    # "You're already watching another channel" banner on the APK while a
    # zombie/other-profile session holds the seat (observed: bedroom
    # blocked by holder_profile_id=default). Last profile wins — same
    # semantics as same-profile channel switch. Multi-account pools still
    # prefer a free fallback above; this only runs when nothing is free.
    if preferred in _active:
        holder = _active[preferred]
        if holder.profile_id != profile_id:
            log.info(
                "iptv_cross_profile_preempted",
                iptv_account_id=preferred,
                holder_profile_id=holder.profile_id,
                holder_session_id=_redact(holder.session_id),
                holder_stream_id=holder.stream_id,
                new_profile_id=profile_id,
                holder_idle_s=round(time.monotonic() - holder.last_seen_at, 1),
            )
            # Snapshot stale data before eviction so it can be
            # transferred to the new session. During cooldown the
            # acquire path can serve this stale body instead of
            # raising an immediate IPTVSlotBusyUpstream — a frozen
            # frame from the previous channel beats a Reconnecting
            # overlay while the circuit decays.
            await _evict(holder)
            return preferred, holder

    # Every account is held or cooling down — the only real all-busy
    # case the pool can't paper over. Surface the same kind of error
    # the strict-pinning code surfaced, with the holder info preserved
    # when the preferred is what's busy (keeps the existing UX message).
    if preferred in _active:
        holder = _active[preferred]
        raise IPTVSlotBusy(
            "All configured accounts are currently in use.",
            details={
                "profile_id": profile_id,
                "preferred_account_id": preferred,
                "pinned_account_id": preferred,  # back-compat for existing tests/UX
                "holder_profile_id": holder.profile_id,
                "reason": "pool_exhausted",
            },
        )
    # Preferred wasn't busy by another session but its circuit was open
    # AND every fallback was also busy/cooling — exhaustively unavailable.
    raise IPTVSlotBusy(
        "All configured accounts are currently cooling down or in use.",
        details={
            "profile_id": profile_id,
            "preferred_account_id": preferred,
            "reason": "pool_exhausted",
        },
    )


async def acquire(
    stream_id: int,
    profile_id: str,
    *,
    client_ip: str = "",
) -> tuple[str, str]:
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
         reuse the same account (channel switch on this TV) OR
         cross-device take-over (different physical device with the
         same profile selected). The two are distinguished by
         ``client_ip`` — same IP = channel switch (no lockout),
         different IP = cross-device (records a preempt lockout that
         blocks the displaced device from immediately taking back).
      3. Different profile → use the profile's pinned account. Raises
         ``IPTVSlotBusy`` if the pinned account is held by another
         profile, OR if the profile is orphaned.

    ``client_ip`` is taken from the request's source IP. Optional for
    backward compat — empty string skips the cross-device lockout
    logic (matches the original behavior).
    """
    async with _lock:
        existing = _find_session_for_profile(profile_id)
        if existing is not None and existing.stream_id == stream_id:
            existing.last_seen_at = time.monotonic()
            # Resuming an abandoned session — log so the soft-release →
            # remount path is observable. Update client_ip to the new
            # caller (covers the case where a different device on the
            # same profile picks up after a clean release on device A).
            # Clear the cached m3u8: a remount means the player tore
            # down hls.js and is starting clean — handing back the
            # previous cached body would just replay the segments the
            # user was already trying to escape from (the "stuck on
            # the last 30s in a loop" UX). Force the next fetch through
            # the fresh upstream path.
            if existing.abandoned_at > 0.0:
                log.info(
                    "iptv_slot_resumed_from_abandon",
                    iptv_session_id=_redact(existing.session_id),
                    iptv_stream_id=stream_id,
                    iptv_profile_id=profile_id,
                    abandoned_for_s=round(time.monotonic() - existing.abandoned_at, 2),
                )
                existing.abandoned_at = 0.0
                existing.released_by_client = False
                existing.last_m3u8_body = None
                existing.last_m3u8_ct = ""
                existing.last_m3u8_at = 0.0
                existing.consecutive_stale_serves = 0
                if client_ip:
                    existing.client_ip = client_ip
            return existing.session_id, existing.account_id

        if existing is not None:
            # About to preempt. Distinguish cross-device from same-device
            # channel switch using client_ip.
            now_mono = time.monotonic()
            is_cross_device = bool(
                client_ip and existing.client_ip and client_ip != existing.client_ip
            )
            if (
                is_cross_device
                and existing.abandoned_at == 0.0
                and not existing.released_by_client
            ):
                # Abandoned (soft-released) sessions are by definition
                # NOT actively in use — the previous device released
                # explicitly. Cross-device takeover should proceed
                # without the active-refusal block; skipped here by
                # the `abandoned_at == 0.0` guard. Same for a session
                # whose reap was cancelled by segment-delivery resurrect
                # (``released_by_client`` stays True): the web layer
                # relinquished its claim once, so another device may
                # take over without the "watching elsewhere" refusal.
                idle_for = now_mono - existing.last_seen_at

                # (A) REFUSE-ON-ACTIVE: existing session is still
                # actively streaming (segment activity within the
                # last `_CROSS_DEVICE_ACTIVE_THRESHOLD_S`). Don't
                # take over — refuse this new device's acquire with a
                # clear "watching on another device" error. The new
                # device's frontend surfaces that message instead of
                # silently preempting and then black-screening when
                # the provider 458s the next m3u8 fetch (because the
                # displaced device's session is still decaying at the
                # provider end).
                if idle_for < _CROSS_DEVICE_ACTIVE_THRESHOLD_S:
                    log.info(
                        "iptv_slot_cross_device_refused_active",
                        iptv_profile_id=profile_id,
                        iptv_stream_id=stream_id,
                        new_client_ip=client_ip,
                        existing_client_ip=existing.client_ip,
                        existing_idle_for_s=round(idle_for, 1),
                    )
                    raise IPTVSlotBusy(
                        "This profile is currently being watched on another "
                        "device. Stop the other device first, or switch to a "
                        "different profile here.",
                        details={
                            "code": "iptv_profile_active_on_other_device",
                            "profile_id": profile_id,
                            "existing_idle_for_s": round(idle_for, 1),
                        },
                    )

                # (B) Idle take-over: existing session has been idle
                # long enough that we treat it as abandoned (device
                # crashed, lost network, app backgrounded past the
                # beacon-release window, etc.). Allow the take-over
                # AND set the ping-pong lockout so the just-displaced
                # device can't immediately come back online and steal
                # back — that would trigger the original ping-pong
                # bug we fixed earlier.
                lockout = _recent_preemptions.get(profile_id)
                if lockout is not None:
                    locked_ip, expires_at = lockout
                    if expires_at > now_mono and locked_ip == client_ip:
                        retry_after = max(0.0, expires_at - now_mono)
                        log.info(
                            "iptv_slot_ping_pong_blocked",
                            iptv_profile_id=profile_id,
                            iptv_stream_id=stream_id,
                            client_ip=client_ip,
                            retry_after_s=round(retry_after, 1),
                        )
                        raise IPTVSlotBusy(
                            "Another device on this profile started watching. "
                            f"Wait {int(retry_after)}s or stop the other device first.",
                            details={
                                "code": "iptv_profile_in_use_by_other_device",
                                "profile_id": profile_id,
                                "retry_after_s": round(retry_after, 1),
                            },
                        )
                _recent_preemptions[profile_id] = (
                    existing.client_ip,
                    now_mono + _PREEMPTION_LOCKOUT_S,
                )
                log.info(
                    "iptv_slot_cross_device_takeover_idle",
                    iptv_profile_id=profile_id,
                    iptv_stream_id=stream_id,
                    displaced_ip=existing.client_ip,
                    new_client_ip=client_ip,
                    displaced_idle_for_s=round(idle_for, 1),
                )
            # Same-device (or unknown-IP) preempt: legitimate channel
            # switch. No checks — proceed exactly like the old code.
            # Snapshot stale data so a cooldown on the new channel can
            # serve a frozen frame instead of an immediate reconnect.
            account_id = existing.account_id
            stale_holder: ActiveStream | None = existing
            await _evict(existing)
        else:
            account_id, stale_holder = await _lease_account(profile_id)

        sid = uuid.uuid4().hex
        now = time.monotonic()
        _active[account_id] = ActiveStream(
            session_id=sid,
            account_id=account_id,
            profile_id=profile_id,
            stream_id=stream_id,
            opened_at=now,
            last_seen_at=now,
            client_ip=client_ip,
        )
        # Transfer stale data from the evicted holder (if any) to the
        # new session. Without this, a fresh session hitting cooldown
        # on its first fetch has no cached body to serve stale — the
        # acquire path raises IPTVSlotBusyUpstream immediately and the
        # frontend shows "Reconnecting" even though the previous session
        # had perfectly serviceable stale data. A frozen frame from the
        # previous channel beats a Reconnecting overlay while the
        # provider's session counter decays.
        if stale_holder is not None and stale_holder.last_m3u8_body is not None:
            fresh = _active[account_id]
            fresh.last_m3u8_body = stale_holder.last_m3u8_body
            fresh.last_m3u8_ct = stale_holder.last_m3u8_ct
            fresh.last_m3u8_at = stale_holder.last_m3u8_at
            fresh.last_good_m3u8_at = stale_holder.last_good_m3u8_at
            fresh.consecutive_stale_serves = stale_holder.consecutive_stale_serves
        log.info(
            "iptv_slot_acquired",
            iptv_session_id=_redact(sid),
            iptv_stream_id=stream_id,
            iptv_account_id=account_id,
            iptv_profile_id=profile_id,
        )
        return sid, account_id


async def release(session_id: str) -> None:
    """Soft-release: mark the slot abandoned but keep it in the pool
    for ``_ABANDON_TTL_S``. A re-acquire for the same (profile, stream)
    inside the grace window reuses the same session — avoiding the
    duplicate auth call that races the provider's still-decaying old
    session and triggers a 458 cascade. The reaper hard-frees expired
    abandoned slots; ``_evict`` (channel-switch preempt) and a fresh
    cross-account acquire still drop them immediately. Idempotent: a
    second release on an already-abandoned session is a no-op.
    """
    async with _lock:
        for s in _active.values():
            if s.session_id == session_id:
                if s.abandoned_at == 0.0:
                    s.abandoned_at = time.monotonic()
                    s.released_by_client = True
                    # Clear any ping-pong lockout for this profile —
                    # we treat soft-release as a clean handoff. The
                    # next acquire (same device coming back, or a
                    # different device on this profile) gets a clean
                    # acquire path. The lockout was a defense against
                    # rapid back-and-forth between active-and-fighting
                    # devices; an explicit release ends the contest.
                    _recent_preemptions.pop(s.profile_id, None)
                    log.info(
                        "iptv_slot_soft_released",
                        iptv_session_id=_redact(session_id),
                        iptv_stream_id=s.stream_id,
                        iptv_account_id=s.account_id,
                        iptv_profile_id=s.profile_id,
                        duration_s=round(time.monotonic() - s.opened_at, 1),
                    )
                return
        return


async def hard_release(session_id: str, *, reason: str = "hard_release") -> None:
    """Public hard-free: drop the session from the pool immediately.

    Use for terminal failures (channel offline / catalogue miss) where
    soft-release's 30s abandon grace would only block other profiles
    from leasing the account. Soft ``release`` remains the path for
    player unmount / remount races that benefit from session reuse.
    """
    await _hard_release(session_id, reason=reason)


async def _hard_release(session_id: str, *, reason: str) -> None:
    """Actually remove a session from the pool: drop ``_active`` entry,
    invalidate the session cache (so segment proxy returns 410), and
    drop the prefetcher. Used by the reaper for abandoned-too-long and
    truly-idle sessions, and by callers that need a synchronous full
    release (e.g. shutdown / tests). Caller must NOT hold ``_lock``.
    """
    async with _lock:
        target: ActiveStream | None = None
        for s in _active.values():
            if s.session_id == session_id:
                target = s
                break
        if target is None:
            return
        _active.pop(target.account_id, None)
        _recent_preemptions.pop(target.profile_id, None)
        log.info(
            "iptv_slot_released",
            iptv_session_id=_redact(session_id),
            iptv_stream_id=target.stream_id,
            iptv_account_id=target.account_id,
            iptv_profile_id=target.profile_id,
            duration_s=round(time.monotonic() - target.opened_at, 1),
            reason=reason,
        )
    # Outside the slot lock: prefetcher + session cache own their own
    # locks; lock-order discipline is "slot lock first, then those".
    await get_cache().delete(f"iptv:session:{session_id}")
    await iptv_prefetch.drop_prefetcher(session_id)


def touch(session_id: str) -> None:
    """Update ``last_seen_at`` on segment activity. No lock — at most one
    entry can match, and racy timestamps are fine.
    """
    for s in _active.values():
        if s.session_id == session_id:
            s.last_seen_at = time.monotonic()
            return


def resume_on_segment_delivery(session_id: str) -> None:
    """Cancel a pending abandon-reap: a successfully delivered media
    segment proves a player is actively consuming this session.

    Why: on the Android TV APK the native player activity covers the
    webview, whose hidden-tab handler fires the release beacon ~5s into
    playback. Without this, the reaper hard-killed the session 30s
    later mid-stream (410s → player error → re-acquire → rebuffer, on
    a ~40s loop — the 2026-07-19 "heavy buffering"). Manifest polls do
    NOT resurrect — a closing browser tab can fire one last poll after
    its beacon; only segment consumption is proof of active playback.
    ``released_by_client`` intentionally stays True so cross-device
    takeover still bypasses the refuse-on-active block.
    """
    for s in _active.values():
        if s.session_id == session_id:
            if s.abandoned_at > 0.0:
                log.info(
                    "iptv_slot_abandon_cancelled_by_segment",
                    iptv_session_id=_redact(session_id),
                    iptv_stream_id=s.stream_id,
                    abandoned_for_s=round(time.monotonic() - s.abandoned_at, 1),
                )
                s.abandoned_at = 0.0
            return


def set_cached_cdn_m3u8_url(session_id: str, cdn_m3u8_url: str) -> None:
    """Cache the full CDN m3u8 URL (with signed token) on the session.
    Subsequent m3u8 refreshes fetch this URL directly, skipping the
    provider auth-host round-trip. See `cached_cdn_m3u8_url` field
    docstring for the rate-limit rationale.
    """
    for s in _active.values():
        if s.session_id == session_id:
            s.cached_cdn_m3u8_url = cdn_m3u8_url
            s.cached_cdn_m3u8_at = time.monotonic()
            return


def get_cached_cdn_m3u8_url(
    session_id: str, *, max_age_s: float = _CDN_M3U8_CACHE_TTL_S
) -> str | None:
    """Return the cached CDN m3u8 URL if fresh (younger than
    ``max_age_s``), else None. Self-prunes the stale entry on miss.
    """
    for s in _active.values():
        if s.session_id != session_id:
            continue
        if s.cached_cdn_m3u8_url is None:
            return None
        age = time.monotonic() - s.cached_cdn_m3u8_at
        if age > max_age_s:
            s.cached_cdn_m3u8_url = None
            s.cached_cdn_m3u8_at = 0.0
            return None
        return s.cached_cdn_m3u8_url
    return None


def clear_cached_cdn_m3u8_url(session_id: str) -> None:
    """Drop the cached CDN URL. Call when the cached URL starts
    returning 4xx (token expired) — the next refresh will re-auth.
    """
    for s in _active.values():
        if s.session_id == session_id:
            s.cached_cdn_m3u8_url = None
            s.cached_cdn_m3u8_at = 0.0
            return


def get_cached_cdn_host(session_id: str) -> str | None:
    """CDN origin (scheme://netloc) parsed from the session's cached
    m3u8 URL. More authoritative than the session-cache cdn_host
    when manifest polls hit the CDN fast-path."""
    cached_url = get_cached_cdn_m3u8_url(session_id)
    if not cached_url:
        return None
    from urllib.parse import urlsplit

    parsed = urlsplit(cached_url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


SEGMENT_FAIL_STREAK_CAP = 2


def record_segment_failure(session_id: str) -> int:
    """Increment the per-session segment failure streak. Returns the
    new count. Clears the cached CDN URL once the cap is reached."""
    for s in _active.values():
        if s.session_id == session_id:
            if s.segment_fail_streak >= SEGMENT_FAIL_STREAK_CAP:
                return s.segment_fail_streak
            s.segment_fail_streak += 1
            streak = s.segment_fail_streak
            if streak >= SEGMENT_FAIL_STREAK_CAP:
                s.cached_cdn_m3u8_url = None
                s.cached_cdn_m3u8_at = 0.0
            return streak
    return 0


def clear_segment_fail_streak(session_id: str) -> None:
    for s in _active.values():
        if s.session_id == session_id:
            s.segment_fail_streak = 0
            return


def segment_fail_streak(session_id: str) -> int:
    for s in _active.values():
        if s.session_id == session_id:
            return s.segment_fail_streak
    return 0


def should_skip_cached_cdn(session_id: str) -> bool:
    """True when this session's CDN edge recently failed segment delivery.

    The m3u8 fast-path must not be used in that state — it was the
    primary driver of ``cached_cdn_hit`` + ``segment_delivery_failed``
    loops where refresh/re-acquire kept serving a dead manifest.
    """
    return segment_fail_streak(session_id) > 0


def remember_last_m3u8(session_id: str, body: bytes, content_type: str) -> None:
    """Store ``body`` as the most recent successfully-served m3u8 for
    ``session_id``. Resets the consecutive-stale-serve counter so the
    next transient burst gets a fresh budget. No-op if the session is
    gone.

    Refuses non-playlist bodies (2026-07-19): the stale-serve paths
    replay this store verbatim to ExoPlayer — one poisoned entry (HTML
    error page cached as "last good") produced a hard
    "does not start with #EXTM3U" player error loop. Ingestion paths
    validate too; this is the last line of defense.
    """
    if not body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
        log.warning(
            "iptv_last_m3u8_rejected_invalid",
            iptv_session_id=session_id[:8],
            bytes=len(body),
        )
        return
    for s in _active.values():
        if s.session_id == session_id:
            s.last_m3u8_body = body
            s.last_m3u8_ct = content_type
            s.last_m3u8_at = time.monotonic()
            s.last_good_m3u8_at = s.last_m3u8_at
            s.consecutive_stale_serves = 0
            return


def last_good_m3u8_age(session_id: str) -> float | None:
    """Seconds since ``session_id`` last served a real playlist, or
    ``None`` if it never has (or the session is gone). Survives
    account rotation — see ``ActiveStream.last_good_m3u8_at``.
    """
    for s in _active.values():
        if s.session_id == session_id:
            if s.last_good_m3u8_at <= 0.0:
                return None
            return time.monotonic() - s.last_good_m3u8_at
    return None


def should_attempt_stale_auth_refresh(session_id: str, *, cooldown_s: float = 60.0) -> bool:
    """Rate-limit proactive full auth refresh during prolonged stale
    HLS poll serves. One attempt per ``cooldown_s`` per session."""
    now = time.monotonic()
    last = _last_stale_auth_refresh_at.get(session_id, 0.0)
    if now - last < cooldown_s:
        return False
    _last_stale_auth_refresh_at[session_id] = now
    return True


def last_m3u8_emergency(session_id: str) -> tuple[bytes, str, float] | None:
    """Last-resort stale serve for ExoPlayer manifest polls — return any
    cached playlist body regardless of age or consecutive-stale cap.
    A frozen frame beats a 409 black screen."""
    for s in _active.values():
        if s.session_id != session_id:
            continue
        if s.last_m3u8_body is None:
            return None
        age = time.monotonic() - s.last_good_m3u8_at
        if s.last_good_m3u8_at <= 0.0:
            age = time.monotonic() - s.last_m3u8_at
        s.consecutive_stale_serves += 1
        return s.last_m3u8_body, s.last_m3u8_ct, age
    return None


def last_m3u8(
    session_id: str,
    *,
    max_age_s: float = 12.0,
    ignore_stale_cap: bool = False,
    use_last_good_age: bool = False,
) -> tuple[bytes, str, float] | None:
    """Return ``(body, content_type, age_s)`` if we have a recent enough
    last-served m3u8 for ``session_id``, else None. Also enforces the
    `_MAX_CONSECUTIVE_STALE_SERVES` cap — once we've served stale that
    many times without an upstream success between them, this returns
    None so the caller surfaces the real error.

    ``ignore_stale_cap`` bypasses the consecutive-stale limit. Used on
    the ExoPlayer/hls.js manifest poll path where a 409 triggers
    fail-fast and a black screen — the cap is for short acquire-path
    transients, not deliberate CDN-only deferred refresh.

    Note (2026-05-31 v48): an earlier v47 added a "cooldown-aware"
    branch that extended the stale window dynamically when the bound
    account was in cooldown (up to ~60s). REVERTED because extending
    stale doesn't help the player progress — it just serves the SAME
    segments. Once the player's buffer drains (~20-25s), it's frozen
    on the last decoded frame waiting for new segments the stale
    m3u8 will never list. User perceived as "freeze city". Original
    short-cushion behavior (~12s) is correct: short transients are
    masked invisibly, anything longer surfaces to the player's
    explicit recovery path (Retry-After + circuit-open countdown)
    where the user gets a visible signal that something's wrong
    instead of staring at a frozen frame.

    ``max_age_s`` caps staleness at ~1 HLS target-duration. Live HLS
    playlists typically list 3-6 segments of 6-12s each; segments
    older than one target-duration tend to have rolled off the CDN's
    sliding window already. A 12s ceiling stays inside the window
    where almost every listed segment is still fetchable.
    """
    for s in _active.values():
        if s.session_id != session_id:
            continue
        if s.last_m3u8_body is None:
            return None
        if use_last_good_age and s.last_good_m3u8_at > 0.0:
            age = time.monotonic() - s.last_good_m3u8_at
        else:
            age = time.monotonic() - s.last_m3u8_at
        if age > max_age_s:
            return None
        if not ignore_stale_cap and s.consecutive_stale_serves >= _MAX_CONSECUTIVE_STALE_SERVES:
            return None
        s.consecutive_stale_serves += 1
        return s.last_m3u8_body, s.last_m3u8_ct, age
    return None


def is_account_circuit_open(account_id: str) -> tuple[bool, float]:
    """STRICT circuit-open check — True only if 3+ consecutive 458s
    tripped the protective circuit.

    Returns ``(is_open, retry_after_s)``.
        Closed: ``(False, 0.0)`` — proxy should hit upstream normally.
        Open:   ``(True, <seconds remaining>)`` — proxy should
                short-circuit and raise IPTVSlotBusyUpstream without
                contacting the provider.

    Used by ``_fetch_and_rewrite_m3u8``'s bound-account short-circuit
    (we don't want a single 458 to lock the bound account for 30s on
    every transient). For rotation candidacy + fallback cooling-down
    detection (where we want the broader signal), use
    ``is_account_in_cooldown`` instead.

    Self-healing: when ``open_until`` passes the strict window is
    cleared (the `last_458_at` tail is preserved so
    `is_account_in_cooldown` can still report the post-458 grace).
    """
    state = _account_circuits.get(account_id)
    if state is None:
        return False, 0.0
    count, open_until, last_458_at = state
    now = time.monotonic()
    if open_until > now:
        return True, open_until - now
    if open_until > 0.0:
        # Strict window elapsed — clear circuit-open marker AND reset
        # the consecutive-458 counter (gives the provider a fresh
        # probe call: one new 458 won't immediately reopen the
        # circuit, it'd take 3 again). Keep last_458_at intact so
        # the EXTENDED cooldown check (`is_account_in_cooldown`) can
        # still report the post-458 grace — the two signals are
        # independent.
        log.info("iptv_account_circuit_closed", iptv_account_id=account_id)
        _account_circuits[account_id] = (0, 0.0, last_458_at)
    return False, 0.0


def is_account_rate_limited(account_id: str) -> tuple[bool, float]:
    """True when the provider returned a real 403/429/458 on this account.

    Placeholder-only / channel-offline probes must NOT trip this — one
    dead channel was poisoning the whole account and blocking metadata +
    every other stream (2026-07-06 regression).
    """
    if limit_streak(account_id) == 0:
        return False, 0.0
    return is_account_in_cooldown(account_id)


def is_account_in_cooldown(account_id: str) -> tuple[bool, float]:
    """EXTENDED cooldown check — True if the strict circuit is open
    OR any 458 happened within the last ``_POST_458_GRACE_S`` seconds.

    Returns ``(is_cooling, remaining_s)`` where ``remaining_s`` is
    ``max(strict_remaining, post_458_grace_remaining)``.

    Used for ROTATION CANDIDACY (don't rotate to an account that just
    458'd — it'd just 458 again and reset the provider's decay timer)
    and CHANNEL-MISSING TRANSIENT DETECTION (the fallback isn't ready
    if it just had a 458, even before 3 strikes trip the strict
    circuit). This catches the 2026-05-30 19:00 UTC failure pattern:
    backup 458'd 2s before primary went placeholder; strict
    `is_account_circuit_open` returned False (count=1, not 3), my
    cooling-down helper returned the original IPTV_CHANNEL_MISSING
    non-retryable error, frontend bailed.

    NOT used for the bound-account short-circuit — see
    `is_account_circuit_open` for that.

    Self-healing: when BOTH signals elapse, pops the entry entirely
    so memory doesn't grow.
    """
    state = _account_circuits.get(account_id)
    if state is None:
        return False, 0.0
    _, open_until, last_458_at = state
    now = time.monotonic()
    strict_remaining = max(0.0, open_until - now)
    # Placeholder pressure (streak still 0) uses a short grace so the
    # UI retries in ~12s instead of sitting on a 60s countdown.
    if _account_limit_streak.get(account_id, 0) == 0 and last_458_at > 0.0:
        grace = _PLACEHOLDER_PRESSURE_GRACE_S
    else:
        grace = session_limit_backoff_s(account_id)
    post_458_remaining = max(0.0, (last_458_at + grace) - now)
    cooldown_remaining = max(strict_remaining, post_458_remaining)
    if cooldown_remaining > 0.0:
        return True, cooldown_remaining
    # Both signals fully elapsed — clean up the entry.
    if last_458_at > 0.0 or open_until > 0.0:
        _account_circuits.pop(account_id, None)
    return False, 0.0


def report_upstream_458(account_id: str, *, count_toward_circuit: bool = True) -> None:
    """Record a 458 from ``account_id``.

    When ``count_toward_circuit=True`` (default — for BOUND-account
    458s): increment the consecutive-458 counter; open the strict
    circuit if the threshold is reached.

    When ``count_toward_circuit=False`` (for ROTATION-ATTEMPT 458s on
    the fallback account): do NOT increment the strict-circuit
    counter (preserves the fallback's strict circuit-closed state so
    a few back-to-back rotation pokes during a provider transient
    don't quarantine the fallback for 30 seconds — see the original
    fix's commit). But STILL update ``last_458_at`` so
    `is_account_in_cooldown` reports the account as cooling for the
    grace window — preventing immediate re-rotation back to a
    just-failed account.

    Called by the proxy on every direct 458 (or 403/429 in the same
    bucket) from the auth host.
    """
    count, open_until, _ = _account_circuits.get(account_id, (0, 0.0, 0.0))
    last_458_at = time.monotonic()
    if count_toward_circuit:
        count += 1
        _account_limit_streak[account_id] = _account_limit_streak.get(account_id, 0) + 1
        if count >= _CIRCUIT_OPEN_THRESHOLD:
            open_until = last_458_at + _CIRCUIT_OPEN_S
            log.warning(
                "iptv_account_circuit_opened",
                iptv_account_id=account_id,
                consecutive_458s=count,
                open_for_s=_CIRCUIT_OPEN_S,
                limit_streak=_account_limit_streak[account_id],
                backoff_s=session_limit_backoff_s(account_id),
            )
    _account_circuits[account_id] = (count, open_until, last_458_at)


def report_upstream_ok(account_id: str) -> None:
    """Reset the circuit for ``account_id``. Called on any non-458
    outcome from the proxy — a 302 follow-through, a CDN error, an
    httpx transport error, etc. Reasoning: the counter measures
    "consecutive 458s." Any interruption by a different outcome
    means we're no longer in a 458 streak.
    """
    state = _account_circuits.get(account_id)
    if state is None:
        return
    count, open_until, last_458_at = state
    if count > 0 or open_until > 0.0 or last_458_at > 0.0:
        log.info(
            "iptv_account_circuit_reset",
            iptv_account_id=account_id,
            had_consecutive_458s=count,
            was_open=open_until > time.monotonic(),
        )
    # A successful 302 (or any non-458 outcome) signals the account
    # is healthy now — clear EVERYTHING including last_458_at so
    # `is_account_in_cooldown` no longer reports it cooling.
    _account_circuits.pop(account_id, None)
    _account_limit_streak.pop(account_id, None)


def reset_circuits_for_tests() -> None:
    _account_circuits.clear()
    _account_limit_streak.clear()
    _last_auth_attempt_at.clear()


def lookup(session_id: str) -> ActiveStream | None:
    for s in _active.values():
        if s.session_id == session_id:
            return s
    return None


def set_prewarmed_fallback(
    session_id: str,
    account_id: str,
    cdn_host: str,
    m3u8_body: bytes,
    m3u8_ct: str,
) -> None:
    """Cache a pre-warmed fallback account's m3u8 + CDN host on the
    bound session. Called by the background prewarm task in the proxy
    after a successful initial m3u8 fetch on the bound account. No-op
    if the session is gone or already has a prewarm (don't clobber).
    """
    for s in _active.values():
        if s.session_id == session_id:
            if s.prewarmed_fallback is not None:
                return  # already prewarmed; don't overwrite
            s.prewarmed_fallback = PrewarmedFallback(
                account_id=account_id,
                cdn_host=cdn_host,
                m3u8_body=m3u8_body,
                m3u8_ct=m3u8_ct,
                prewarmed_at=time.monotonic(),
            )
            log.info(
                "iptv_prewarmed_fallback_cached",
                iptv_session_id=_redact(session_id),
                iptv_account_id=account_id,
                cdn_host=cdn_host,
                body_bytes=len(m3u8_body),
            )
            return


def mark_prewarm_attempted(session_id: str) -> None:
    """Stamp the session's `prewarm_last_attempt_at` to now.

    Called by the proxy's `_prewarm_fallback` task at start-of-attempt
    (NOT only on success). Pair with `should_attempt_prewarm` to gate
    re-firing. See `_PREWARM_RETRY_COOLDOWN_S` for the rationale.
    """
    for s in _active.values():
        if s.session_id == session_id:
            s.prewarm_last_attempt_at = time.monotonic()
            return


def should_attempt_prewarm(session_id: str) -> bool:
    """Return True if a prewarm task should fire for this session.

    False when (a) there's already a cached prewarm (the existing
    cache is fresh enough — let it expire on its own; popping is
    consumer's job on rotation), or (b) we attempted in the last
    `_PREWARM_RETRY_COOLDOWN_S` seconds regardless of outcome.

    This is the load-bearing gate against the v47 "prewarm cascade"
    bug — without (b), failed prewarms during a provider placeholder
    cascade re-fired on every m3u8 refresh, amplifying the cascade.
    """
    for s in _active.values():
        if s.session_id != session_id:
            continue
        if s.prewarmed_fallback is not None:
            return False
        if s.prewarm_last_attempt_at:
            age = time.monotonic() - s.prewarm_last_attempt_at
            if age < _PREWARM_RETRY_COOLDOWN_S:
                return False
        return True
    return False


def pop_prewarmed_fallback(
    session_id: str, *, expected_account_id: str, max_age_s: float = _PREWARM_MAX_AGE_S
) -> PrewarmedFallback | None:
    """Consume the prewarmed cache (single-use). Returns the entry only
    if it matches ``expected_account_id`` AND is younger than
    ``max_age_s``. Clears the slot's prewarm regardless of match —
    a mismatched / stale entry isn't going to be useful for a future
    rotation either.
    """
    for s in _active.values():
        if s.session_id != session_id:
            continue
        pre = s.prewarmed_fallback
        s.prewarmed_fallback = None  # single-use; clear in all cases
        if pre is None:
            return None
        if pre.account_id != expected_account_id:
            log.info(
                "iptv_prewarmed_fallback_mismatch",
                iptv_session_id=_redact(session_id),
                cached_account=pre.account_id,
                expected_account=expected_account_id,
            )
            return None
        age_s = time.monotonic() - pre.prewarmed_at
        if age_s > max_age_s:
            log.info(
                "iptv_prewarmed_fallback_expired",
                iptv_session_id=_redact(session_id),
                age_s=round(age_s, 1),
            )
            return None
        return pre
    return None


async def try_rotate_account(session_id: str) -> str | None:
    """Silently swap the session's bound account to a different
    pool member. Returns the NEW account_id on success, or ``None`` if
    no candidate exists (only one account configured, or every other
    account is held / cooling down).

    Called by the stream proxy on a provider 458 (or proxy-side
    circuit-open short-circuit, which surfaces as the same
    ``IPTVSlotBusyUpstream``). The caller MUST re-issue the upstream
    fetch using the returned account_id; this helper only updates
    bookkeeping.

    What gets rotated atomically (under ``_lock``):
      * ``_active`` is rekeyed from the old account_id to the new one.
      * The ``ActiveStream.account_id`` field is updated.
      * The cached last-served m3u8 body is CLEARED — segments listed
        in it reference the old account's CDN host and would 410 if
        the player followed them on the new account's CDN.

    What happens AFTER the lock releases:
      * The per-session prefetcher is dropped (CDN host changed; the
        ring would otherwise serve stale segment fetches against the
        old upstream). The next m3u8 response recreates it with the
        new cdn_host.

    The original account's circuit breaker state is NOT cleared — the
    458 that triggered rotation already incremented its counter, and
    we want that account to stay in cooldown until the provider's
    session counter actually decays. Rotation is silent at the player
    layer: same ``session_id``, different upstream credentials.

    No frontend changes required: segment URLs in the m3u8 body are
    rewritten to ``/iptv/stream/segment/{session_id}/...``, and the
    proxy looks up the session cache (with the new cdn_host) at
    segment-fetch time.

    Idempotent: calling on an unknown session_id returns ``None``.
    """
    new_account_id: str | None = None
    old_account_id: str | None = None
    async with _lock:
        target: ActiveStream | None = None
        for s in _active.values():
            if s.session_id == session_id:
                target = s
                break
        if target is None:
            return None
        old_account_id = target.account_id

        settings = get_settings()
        for candidate in settings.accounts:
            if candidate.id == old_account_id:
                continue
            if candidate.id in _active:
                continue
            if is_account_in_cooldown(candidate.id)[0]:
                continue
            new_account_id = candidate.id
            break

        if new_account_id is None:
            return None

        # Atomic rekey under the lock.
        _active.pop(old_account_id, None)
        target.account_id = new_account_id
        target.last_m3u8_body = None
        target.last_m3u8_ct = ""
        target.last_m3u8_at = 0.0
        target.consecutive_stale_serves = 0
        _active[new_account_id] = target
        log.warning(
            "iptv_account_rotated",
            iptv_session_id=_redact(session_id),
            iptv_stream_id=target.stream_id,
            iptv_profile_id=target.profile_id,
            from_account_id=old_account_id,
            to_account_id=new_account_id,
        )

    # Outside the slot lock: lock-order discipline is "slot lock first,
    # then prefetcher / session cache". The cdn_host stored in the
    # session cache is updated by the caller via its next
    # _remember_session call after the successful re-fetch.
    await iptv_prefetch.drop_prefetcher(session_id)
    return new_account_id


async def _reap_loop() -> None:
    """Hard-release expired sessions.

    Two reaper triggers:
      * idle  — no segment activity (`last_seen_at`) for > IDLE_TTL_S
                (5 min). Catches clients that crashed without a clean
                release.
      * abandoned-expired — soft-released sessions whose grace window
                            has elapsed (no re-acquire within
                            `_ABANDON_TTL_S`). Catches the "user
                            actually left for good" case.
    """
    while True:
        try:
            await asyncio.sleep(REAPER_INTERVAL_S)
        except asyncio.CancelledError:
            return
        now = time.monotonic()
        to_release: list[tuple[str, str, float]] = []
        for s in list(_active.values()):
            if s.abandoned_at > 0 and now - s.abandoned_at > _ABANDON_TTL_S:
                to_release.append(
                    (
                        s.session_id,
                        "abandon_grace_expired",
                        now - s.abandoned_at,
                    )
                )
                continue
            idle_for = now - s.last_seen_at
            if idle_for > IDLE_TTL_S:
                to_release.append((s.session_id, "idle_timeout", idle_for))
        for sid, reason, age_s in to_release:
            log.warning(
                "iptv_slot_reaped",
                iptv_session_id=_redact(sid),
                reason=reason,
                age_s=round(age_s, 1),
            )
            await _hard_release(sid, reason=reason)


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
    _last_stale_auth_refresh_at.clear()
