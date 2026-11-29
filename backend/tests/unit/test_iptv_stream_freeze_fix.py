"""Tests for the 2026-06-10 long-running-stream freeze + rate-limit fix.

Symptoms fixed:
  * A live stream froze, then channel-switching stuck on "Acquiring
    stream slot…" — root cause was a single m3u8 acquire/refresh
    running 120-160s because the 4-host × 2-account rotation had no
    wall-clock ceiling and each dead host took ~10s to nginx-502.
  * The 160s in-flight loops kept hammering the provider after the
    user channel-surfed away (zombie sessions) → 458 storm.

The fixes under test:
  1. `_FETCH_DEADLINE_S` wall-clock budget bounds the host loop.
  2. Orphan-abort: the loop bails when its session is evicted mid-fetch.
  3. `failover` pool-wide all-hosts-down cooldown short-circuits the
     thundering-herd re-probe of dead hosts.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from app.api import iptv_stream_proxy
from app.cache.memory import MemoryCache
from app.cache.factory import set_cache
from app.config import reset_settings_cache
from app.errors import IPTVSlotBusyUpstream
from app.iptv import failover, slot
from app.iptv.slot import ActiveStream


HOST_A = "http://host-a.example.com"
HOST_B = "http://host-b.example.com"
HOST_C = "http://host-c.example.com"
STREAM_ID = 778899
SESSION_ID = "freeze-test-session-aaaaaa"
PROFILE_ID = "bedroom"
ACCOUNT_ID = "acct1"

CDN_PLAYLIST_BODY = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:6\n"
    "#EXT-X-MEDIA-SEQUENCE:1234\n"
    "#EXTINF:6.0,\n"
    "/hls/abc123/seg1.ts\n"
    "#EXTINF:6.0,\n"
    "/hls/abc123/seg2.ts\n"
)
PLACEHOLDER_BODY = (
    "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:15\n"
    "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:15.0,\nblack.ts\n#EXT-X-ENDLIST\n"
)


@pytest.fixture(autouse=True)
def _iptv_segment_probe_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(*_args: object, **_kwargs: object) -> tuple[bool, str]:
        return True, "ok"

    monkeypatch.setattr(iptv_stream_proxy, "_probe_upstream_segment", _ok)


@pytest.fixture
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_cache(MemoryCache())
    monkeypatch.setenv("IPTV_HOSTS", f"{HOST_A},{HOST_B},{HOST_C}")
    monkeypatch.setenv(
        "IPTV_ACCOUNTS", json.dumps([{"id": ACCOUNT_ID, "username": "u", "password": "p"}])
    )
    reset_settings_cache()
    failover.reset_for_tests()
    slot.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    yield
    failover.reset_for_tests()
    slot.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    reset_settings_cache()


def _client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler, follow_redirects=False)


def _seed_session(account_id: str = ACCOUNT_ID) -> None:
    import time as _t

    now = _t.monotonic()
    slot._active[account_id] = ActiveStream(
        session_id=SESSION_ID,
        account_id=account_id,
        profile_id=PROFILE_ID,
        stream_id=STREAM_ID,
        opened_at=now,
        last_seen_at=now,
    )


# ─────────────── active-session offline reclassification backoff ───────────


def test_active_session_offline_verdict_bounded_backoff(_env: None) -> None:
    """An actively-polling session whose last GOOD playlist is recent-ish
    (within the trust window) gets the fast 30s transient; once the outage
    outlives the trust window it escalates to the slow 60s backoff while
    STAYING retryable (circuit_open) so it self-recovers when the channel
    returns. Regression guard for the 2026-07-16 livelock where a dead
    channel that ExoPlayer kept polling was reclassified as a 30s
    transient FOREVER (stuck on 'syncing your session')."""
    import time as _t

    _seed_session()
    record = slot._active[ACCOUNT_ID]
    now = _t.monotonic()
    record.last_seen_at = now  # player still polling

    # Recent good playlist (60s < trust window) → fast transient.
    record.last_good_m3u8_at = now - 60.0
    busy = iptv_stream_proxy._busy_if_recently_streaming(
        stream_id=STREAM_ID, session_id=SESSION_ID
    )
    assert busy is not None
    details = busy.details or {}
    assert details.get("circuit_open") is True
    assert details.get("reason") == "active_session_offline_verdict"
    assert details.get("retry_after_s") == iptv_stream_proxy._RECENT_PLAYBACK_RETRY_AFTER_S

    # Extended outage (older than the trust window) → slow backoff, still
    # retryable so the client keeps self-recovering.
    record.last_good_m3u8_at = (
        now - (iptv_stream_proxy._RECENT_PLAYBACK_TRUST_WINDOW_S + 30.0)
    )
    busy = iptv_stream_proxy._busy_if_recently_streaming(
        stream_id=STREAM_ID, session_id=SESSION_ID
    )
    assert busy is not None
    details = busy.details or {}
    assert details.get("circuit_open") is True, "must stay retryable for self-recovery"
    assert details.get("reason") == "extended_provider_outage"
    assert details.get("retry_after_s") == iptv_stream_proxy._EXTENDED_OUTAGE_RETRY_AFTER_S


# ───────────────────────── failover cooldown unit ─────────────────────────


def test_all_hosts_cooling_lifecycle(_env: None) -> None:
    assert failover.all_hosts_cooling() == 0.0
    failover.note_all_hosts_down()
    remaining = failover.all_hosts_cooling()
    assert 0.0 < remaining <= failover._ALL_HOSTS_DOWN_COOLDOWN_S
    failover.clear_all_hosts_down()
    assert failover.all_hosts_cooling() == 0.0


# ───────────────────────── deadline budget ─────────────────────────


async def test_fetch_deadline_aborts_host_loop_as_transient(
    monkeypatch: pytest.MonkeyPatch, _env: None
) -> None:
    """With the budget already spent, the host loop must NOT issue any
    upstream auth call — it surfaces a retryable transient immediately
    instead of grinding through 4 hosts × ~10s each (the 120-160s hang).
    """
    monkeypatch.setattr(iptv_stream_proxy, "_FETCH_DEADLINE_S", -1.0)
    auth_calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)  # probe — host alive
        if "/live/" in request.url.path:
            auth_calls.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://cdn/x.m3u8"})
        raise AssertionError(f"unexpected: {request.url}")

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        with pytest.raises(IPTVSlotBusyUpstream) as exc:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
            )

    assert auth_calls == []  # deadline gate fired before any auth hit
    details = exc.value.details or {}
    assert details.get("reason") == "fetch_deadline_exhausted"
    assert details.get("circuit_open") is True
    assert details.get("retry_after_s") == 5.0
    # Partial coverage (0 hosts tried) must NOT arm the pool cooldown.
    assert failover.all_hosts_cooling() == 0.0


# ───────────────────────── orphan-abort ─────────────────────────


async def test_orphaned_session_aborts_without_hammering(
    monkeypatch: pytest.MonkeyPatch, _env: None
) -> None:
    """If the session is evicted mid-fetch (channel switch), the loop
    must stop immediately rather than keep authenticating against the
    provider under a dead session — the zombie-session 458 amplifier.
    We evict during the healthy_host probe so the loop's first
    iteration sees the session gone.
    """
    _seed_session()
    auth_calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            # Simulate the user switching channels: the slot pool evicts
            # this session while our fetch is in flight.
            slot._active.pop(ACCOUNT_ID, None)
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls.append(str(request.url))
            return httpx.Response(302, headers={"location": "http://cdn/x.m3u8"})
        raise AssertionError(f"unexpected: {request.url}")

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        with pytest.raises(IPTVSlotBusyUpstream):
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
            )

    assert auth_calls == []  # never hammered upstream after eviction


async def test_live_session_not_aborted_as_orphan(
    monkeypatch: pytest.MonkeyPatch, _env: None
) -> None:
    """Regression guard: a session that STAYS active must fetch normally
    — the orphan-abort only fires on a was-active→evicted transition."""
    _seed_session()

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "host-a.example.com" in str(request.url) and "/live/" in request.url.path:
            return httpx.Response(302, headers={"location": "http://cdn-a.example.com/hls/abc123/i.m3u8"})
        if "cdn-a" in str(request.url):
            return httpx.Response(
                200, content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected: {request.url}")

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
        )
    assert "seg1.ts" in body
    assert cdn_host == "http://cdn-a.example.com"


# ───────────── pool cooldown: arm on exhaustion, short-circuit siblings ─────


async def test_all_hosts_down_arms_cooldown_then_short_circuits(
    monkeypatch: pytest.MonkeyPatch, _env: None
) -> None:
    """First fetch: every host 5xx → arms the pool cooldown. Second
    fetch while cooling: short-circuits with NO upstream call at all."""
    call_log: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            call_log.append(str(request.url))
            return httpx.Response(503)  # every host's backend is sick
        raise AssertionError(f"unexpected: {request.url}")

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        with pytest.raises(IPTVSlotBusyUpstream):
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
            )
        # All 3 hosts were probed → cooldown armed.
        assert len(call_log) >= 3
        assert failover.all_hosts_cooling() > 0.0

        # Sibling request while cooling: zero new upstream calls.
        calls_before = len(call_log)
        with pytest.raises(IPTVSlotBusyUpstream) as exc:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID, session_id="other-session", account_id=ACCOUNT_ID
            )
        assert len(call_log) == calls_before  # short-circuited
        assert (exc.value.details or {}).get("reason") == "all_hosts_cooling"


async def test_successful_fetch_clears_pool_cooldown(
    monkeypatch: pytest.MonkeyPatch, _env: None
) -> None:
    """A clean fetch drops any armed cooldown so recovery is immediate."""
    failover.note_all_hosts_down()
    assert failover.all_hosts_cooling() > 0.0

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "host-a.example.com" in str(request.url) and "/live/" in request.url.path:
            return httpx.Response(302, headers={"location": "http://cdn-a.example.com/hls/abc123/i.m3u8"})
        if "cdn-a" in str(request.url):
            return httpx.Response(
                200, content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected: {request.url}")

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        # is_rotation_attempt=True bypasses the cooling gate so we can
        # reach a real fetch and prove success CLEARS the cooldown.
        body, _, _ = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
            is_rotation_attempt=True,
        )
    assert "seg1.ts" in body
    assert failover.all_hosts_cooling() == 0.0


# ───────── regression: dead bound account must NOT starve rotation ─────────


@pytest.fixture
def _env_two_accounts(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_cache(MemoryCache())
    monkeypatch.setenv("IPTV_HOSTS", f"{HOST_A},{HOST_B},{HOST_C}")
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        json.dumps(
            [
                {"id": "acct_a", "username": "ua", "password": "pa"},
                {"id": "acct_b", "username": "ub", "password": "pb"},
            ]
        ),
    )
    reset_settings_cache()
    failover.reset_for_tests()
    slot.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    yield
    failover.reset_for_tests()
    slot.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    reset_settings_cache()


async def test_dead_bound_account_failfast_then_rotation_succeeds(
    monkeypatch: pytest.MonkeyPatch, _env_two_accounts: None
) -> None:
    """THE regression that broke every channel: a slow/dead host on the
    bound account must (a) fail fast — each host tried exactly ONCE, no
    double-retry on the connection error — and (b) leave enough budget
    that rotation to the OTHER account runs and succeeds.

    Account A's every `/live/` hit raises a ConnectError (stand-in for
    the dead host that previously got retried into an 8s-per-host stall
    that blew the shared deadline). Account B serves normally. Expected:
    A's hosts each hit once, then rotation to B → playlist returned.
    """
    a_live_hits: list[str] = []
    b_served = {"n": 0}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        url = str(request.url)
        if "/player_api.php" in path:
            return httpx.Response(401)  # probe — all hosts "alive"
        if "/live/" in path:
            if "/ua/" in url:  # account A — dead
                a_live_hits.append(url)
                raise httpx.ConnectError("connection refused")
            if "/ub/" in url:  # account B — healthy
                return httpx.Response(
                    302, headers={"location": "http://cdn-b.example.com/hls/abc123/i.m3u8"}
                )
        if "cdn-b.example.com" in url:
            b_served["n"] += 1
            return httpx.Response(
                200, content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected: {url}")

    # Seed an active session bound to account A so rotation has bookkeeping.
    import time as _t

    now = _t.monotonic()
    slot._active["acct_a"] = ActiveStream(
        session_id=SESSION_ID, account_id="acct_a", profile_id=PROFILE_ID,
        stream_id=STREAM_ID, opened_at=now, last_seen_at=now,
    )

    async with _client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_with_optional_rotation(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id="acct_a"
        )

    # Rotation reached account B and it served the channel.
    assert "seg1.ts" in body
    assert cdn_host == "http://cdn-b.example.com"
    assert b_served["n"] >= 1
    # CRITICAL: each of account A's dead hosts was hit AT MOST ONCE — no
    # double-retry on the connection error (the budget-burning bug).
    from collections import Counter

    per_host = Counter(a_live_hits)
    assert per_host, "account A should have been tried before rotation"
    assert all(c == 1 for c in per_host.values()), f"double-retry detected: {per_host}"
