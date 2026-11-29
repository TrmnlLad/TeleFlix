"""Integration test for the account-pool rotation on provider 458.

Covers the user's primary remaining failure mode: a long-running stream
gets 458'd by the provider on its bound account, and instead of
surfacing a Reconnecting UI we silently rotate to the other configured
account and continue.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator

import httpx
import pytest
from fastapi import HTTPException

from app.api import iptv_stream_proxy
from app.cache.memory import MemoryCache
from app.cache.factory import set_cache
from app.config import reset_settings_cache
from app.errors import IPTVChannelMissing, IPTVSlotBusyUpstream
from app.iptv import failover, slot
from app.iptv.slot import ActiveStream


HOST = "http://host-x.example.com"
STREAM_ID = 99999
SESSION_ID = "rotation-test-session-aaaaaa"
PROFILE_ID = "test-profile"

ACCT_A = {"id": "acct_a", "username": "ua", "password": "pa"}
ACCT_B = {"id": "acct_b", "username": "ub", "password": "pb"}

CDN_PLAYLIST_BODY = (
    # Multi-segment to match real-world live HLS playlists. The
    # `_looks_like_placeholder` detector flags single-segment short
    # bodies as offline-placeholder (the production case it was
    # written to catch: ~162-byte single-segment fake playlists).
    # Real live playlists carry 3-6 segments at the live edge.
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:6\n"
    "#EXT-X-MEDIA-SEQUENCE:9999\n"
    "#EXTINF:6.0,\n"
    "/hls/zzz/seg1.ts\n"
    "#EXTINF:6.0,\n"
    "/hls/zzz/seg2.ts\n"
    "#EXTINF:6.0,\n"
    "/hls/zzz/seg3.ts\n"
)
PLACEHOLDER_BODY = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:15\n"
    "#EXT-X-MEDIA-SEQUENCE:0\n"
    "#EXTINF:15.0,\n"
    "black.ts\n"
    "#EXT-X-ENDLIST\n"
)


@pytest.fixture(autouse=True)
def _iptv_segment_probe_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(*_args: object, **_kwargs: object) -> tuple[bool, str]:
        return True, "ok"

    monkeypatch.setattr(iptv_stream_proxy, "_probe_upstream_segment", _ok)


@pytest.fixture
def memory_cache_installed() -> MemoryCache:
    cache = MemoryCache()
    set_cache(cache)
    return cache


@pytest.fixture
def _two_account_env(
    monkeypatch: pytest.MonkeyPatch,
    memory_cache_installed: MemoryCache,
) -> Iterator[None]:
    monkeypatch.setenv("IPTV_HOSTS", HOST)
    monkeypatch.setenv("IPTV_ACCOUNTS", json.dumps([ACCT_A, ACCT_B]))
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


def _make_stream_client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=handler, follow_redirects=False)


def _seed_active_session(account_id: str) -> None:
    """Plant an active session directly into slot state so we can
    exercise _fetch_with_optional_rotation without spinning up the
    full FastAPI request stack. Mirrors what slot.acquire would have
    inserted on a normal cold acquire."""
    now = time.monotonic()
    slot._active[account_id] = ActiveStream(
        session_id=SESSION_ID,
        account_id=account_id,
        profile_id=PROFILE_ID,
        stream_id=STREAM_ID,
        opened_at=now,
        last_seen_at=now,
    )


async def test_provider_458_on_bound_account_rotates_silently(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Provider 458's account A's auth call. _fetch_with_optional_rotation
    asks the slot pool for a fallback, rotates to account B, retries —
    second fetch succeeds. Caller sees a normal (body, ct, cdn_host)
    tuple, no exception surfaced."""
    _seed_active_session(ACCT_A["id"])

    auth_calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            # The username appears verbatim in the URL — that's how we
            # know which account this call came from.
            if ACCT_A["username"] in url:
                auth_calls.append(ACCT_A["id"])
                return httpx.Response(458, content=b"session limit")
            if ACCT_B["username"] in url:
                auth_calls.append(ACCT_B["id"])
                return httpx.Response(
                    302,
                    headers={"location": "http://cdn-x.example.com/hls/zzz/idx.m3u8"},
                )
        if "cdn-x.example.com" in url:
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        body, _, cdn_host = await iptv_stream_proxy._fetch_with_optional_rotation(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
        )

    assert auth_calls == [ACCT_A["id"], ACCT_B["id"]]
    assert cdn_host == "http://cdn-x.example.com"
    assert "seg1.ts" in body  # rewritten segment URL in response
    # Slot state rotated: account B now holds the session, A is freed.
    assert ACCT_A["id"] not in slot._active
    assert ACCT_B["id"] in slot._active
    assert slot._active[ACCT_B["id"]].session_id == SESSION_ID


async def test_channel_missing_on_account_a_rotates_to_account_b(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Placeholder verdict on the bound account triggers rotation to
    the fallback account. Critical invariant: providers rate-limit
    accounts INDEPENDENTLY (verified 2026-06-02 ~16:58 with curl —
    `backup` returned 162-byte black.ts placeholder for stream 552874
    while `primary` returned a real 528-byte playlist with 6 segments
    on the same host at the same instant). The whole purpose of
    configuring 2 accounts is to rotate when one is rate-limited.
    Skipping cold rotation defeats failover entirely.
    """
    _seed_active_session(ACCT_A["id"])

    auth_calls_per_host_per_account: dict[str, list[str]] = {
        ACCT_A["id"]: [],
        ACCT_B["id"]: [],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" not in url:
            raise AssertionError(f"unexpected request: {url}")
        acct_id = ACCT_A["id"] if ACCT_A["username"] in url else ACCT_B["id"]
        auth_calls_per_host_per_account[acct_id].append(url)
        if acct_id == ACCT_A["id"]:
            # Account A's CDN returns placeholder for this stream.
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        # Account B serves the channel normally — different rate-limit
        # state at the provider, so the channel is reachable.
        return httpx.Response(
            302,
            headers={"location": "http://cdn-x.example.com/hls/zz/idx.m3u8"},
        )

    def handle_with_cdn(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cdn-x.example.com" in url:
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return handle(request)

    async with _make_stream_client(httpx.MockTransport(handle_with_cdn)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        body, _, cdn_host = await iptv_stream_proxy._fetch_with_optional_rotation(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
        )

    # Account A asked (placeholder verdict), then rotated to account B
    # which served the channel cleanly. Both accounts touched proves
    # the failover path fired — without it, a rate-limited bound
    # account would block ALL channels even when the fallback works.
    assert len(auth_calls_per_host_per_account[ACCT_A["id"]]) >= 1
    assert len(auth_calls_per_host_per_account[ACCT_B["id"]]) >= 1
    assert cdn_host == "http://cdn-x.example.com"
    assert "seg1.ts" in body
    # Slot state rotated to B
    assert ACCT_A["id"] not in slot._active
    assert ACCT_B["id"] in slot._active


async def test_placeholder_on_acquire_surfaces_channel_offline(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """All-host placeholder means this stream is offline — not account rate-limit."""
    _seed_active_session(ACCT_A["id"])

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVChannelMissing) as exc_info:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCT_A["id"],
            )
    assert (exc_info.value.details or {}).get("reason") == "all_hosts_offline"
    assert slot.limit_streak(ACCT_A["id"]) == 0


async def test_rotation_458_does_not_burn_fallback_circuit(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """When a rotation attempt 458s on the fallback account, that 458
    must NOT be counted toward the fallback's circuit. Otherwise three
    rotation attempts on a provider-wide transient would open the
    fallback's circuit and leave the user with no viable account for
    the next 30s — the exact pattern that produced the 2026-05-29
    00:24 UTC user-visible channel-offline error.
    """
    _seed_active_session(ACCT_A["id"])

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            # Both accounts 458 — provider-wide transient
            return httpx.Response(458, content=b"session limit")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        # Three rotation attempts within ~1s — would have tripped the
        # fallback's circuit (3 consecutive 458s) under the old
        # behavior. Each call: bound A 458 → rotate to B → B 458 →
        # raise. The B 458 must NOT be counted.
        for _ in range(3):
            with pytest.raises(IPTVSlotBusyUpstream):
                await iptv_stream_proxy._fetch_with_optional_rotation(
                    stream_id=STREAM_ID,
                    session_id=SESSION_ID,
                    account_id=ACCT_A["id"],
                )

    # Fallback account B's circuit must STILL be closed — its 458s
    # came from rotation attempts, not direct bound-account use.
    is_b_open, _ = slot.is_account_circuit_open(ACCT_B["id"])
    assert not is_b_open, "fallback circuit should not open from rotation 458s"
    # Bound account A's circuit-counter received the bound 458s normally;
    # we don't assert its state precisely (3 consecutive may or may not
    # have opened it depending on threshold) — the load-bearing
    # assertion is that B stayed clean.


async def test_recent_458_on_fallback_triggers_cooldown_transient(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Regression for the 2026-05-30 19:00 UTC failure.

    Bound = primary, fallback = backup. Backup just had a SINGLE 458
    (not enough to open its strict circuit — counter=1 < 3). Then
    primary goes channel-missing. Before this fix, the cooling-down
    check only consulted the strict `is_account_circuit_open`,
    returned False, and the original IPTV_CHANNEL_MISSING propagated
    raw to the frontend → blackscreen.

    Post-fix: the helper uses `is_account_in_cooldown` which reports
    True for any 458 within the post-458 grace window (30s), so the
    response surfaces as IPTVSlotBusyUpstream(circuit_open=True) and
    the frontend's auto-retry path engages.
    """
    _seed_active_session(ACCT_A["id"])
    # Backup had 1 458 ~2 seconds ago — not enough for the strict
    # circuit to be open, but absolutely cooling down at the provider.
    slot.report_upstream_458(ACCT_B["id"])
    # Sanity: strict circuit must NOT be open (count=1, need 3)
    is_strict_open, _ = slot.is_account_circuit_open(ACCT_B["id"])
    assert is_strict_open is False
    # But extended cooldown must report cooling
    is_cooling, remaining = slot.is_account_in_cooldown(ACCT_B["id"])
    assert is_cooling is True
    assert remaining > 0.0

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream) as ei:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )

    details = ei.value.details or {}
    assert details.get("circuit_open") is True, (
        "single recent 458 on fallback MUST surface as transient"
    )
    assert details.get("retry_after_s", 0) > 0


async def test_458_then_rotation_to_channel_missing_surfaces_transient(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Regression for the 2026-05-30 00:20 UTC failure.

    Sequence: bound account A returns 458 → rotation to B happens → B
    returns channel-missing (all-hosts-offline). The pre-fix code path
    let IPTVChannelMissing escape upward past the IPTVSlotBusyUpstream
    handler without applying the cooling-down check — surfacing a
    non-retryable code to the frontend even though A's circuit was
    just opening and would have cleared in ~28s. Frontend killed the
    auto-retry; user saw a blackscreen with no recovery.

    Post-fix: nested try-except in the rotation-retry path catches
    the IPTVChannelMissing and runs the cooling-down check. With A's
    circuit open, IPTVSlotBusyUpstream(circuit_open=True) is surfaced
    so the frontend's existing circuit-open auto-retry path takes
    over.
    """
    _seed_active_session(ACCT_A["id"])
    # Open account A's circuit so the cooling-down check has signal
    # (this mirrors the production state — A had just hit 3
    # consecutive 458s and opened its own circuit moments before).
    for _ in range(5):
        slot.report_upstream_458(ACCT_A["id"])
    is_a_open, _ = slot.is_account_circuit_open(ACCT_A["id"])
    assert is_a_open, "test setup: account A's circuit should be open"

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" not in url:
            raise AssertionError(f"unexpected request: {url}")
        # Account A 458s (provider rate-limit on the bound account)
        if ACCT_A["username"] in url:
            return httpx.Response(458, content=b"session limit")
        # Account B all-hosts-offline (placeholder)
        if ACCT_B["username"] in url:
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError("unreachable")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        # The CRITICAL assertion: this must raise IPTVSlotBusyUpstream
        # (retryable transient with circuit_open + retry_after_s), NOT
        # IPTVChannelMissing (non-retryable channel-offline).
        with pytest.raises(IPTVSlotBusyUpstream) as ei:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCT_A["id"],
            )

    details = ei.value.details or {}
    assert details.get("circuit_open") is True, (
        "must carry circuit_open=True so the frontend's existing "
        "circuit-open auto-retry path engages"
    )
    assert details.get("retry_after_s", 0) > 0


async def test_channel_missing_with_fallback_circuit_open_returns_transient(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Channel-missing on bound account + fallback account circuit-open
    must surface as a TRANSIENT IPTVSlotBusyUpstream (not
    IPTVChannelMissing) so the frontend auto-retries after the
    circuit closes. Mirrors the 2026-05-29 00:24 UTC failure where
    backup hit all-hosts-offline while primary's circuit had ~25s
    left from a prior 458 burst.
    """
    _seed_active_session(ACCT_A["id"])
    # Open account B's circuit by tripping it consecutively.
    for _ in range(5):
        slot.report_upstream_458(ACCT_B["id"])
    is_open, _ = slot.is_account_circuit_open(ACCT_B["id"])
    assert is_open, "test setup: account B's circuit should be open"

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream) as ei:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )

    details = ei.value.details or {}
    assert details.get("circuit_open") is True
    assert details.get("retry_after_s", 0) > 0
    # Slot stays on A — we did NOT rotate (rotation was blocked by
    # circuit-open), so the player retries through the same session.
    assert ACCT_A["id"] in slot._active


async def test_provider_458_with_no_fallback_propagates(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Account B is also held (by another session). Rotation can't find
    a candidate, so the original IPTVSlotBusyUpstream propagates and the
    caller's transient-handling path takes over."""
    _seed_active_session(ACCT_A["id"])
    # Plant a second active session on B so rotation has no destination.
    now = time.monotonic()
    slot._active[ACCT_B["id"]] = ActiveStream(
        session_id="other-session",
        account_id=ACCT_B["id"],
        profile_id="other-profile",
        stream_id=11111,
        opened_at=now,
        last_seen_at=now,
    )

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url and ACCT_A["username"] in url:
            return httpx.Response(458, content=b"session limit")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream):
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCT_A["id"],
            )

    # Original session still on A — rotation was attempted and failed,
    # state unchanged.
    assert ACCT_A["id"] in slot._active
    assert slot._active[ACCT_A["id"]].session_id == SESSION_ID


# ---------- recent-playback reclassification (2026-06-10 fix) ----------
#
# The panel serves the SAME placeholder playlist when an account is
# over its connection limit as when a channel is genuinely off-air.
# Mid-stream (expired-token re-auth racing the provider's session-
# counter decay) BOTH accounts can be over-limit at once — the
# two-account placeholder concordance then proves "over limit", not
# "offline". Observed 2026-06-10 02:45 & 03:32 UTC: stream 552939
# branded offline after 31/36 min of playback, streaming again
# minutes later. The fatal 404 killed LivePage's auto-retry
# (IPTV_CHANNEL_MISSING is in its non-retryable set).


async def test_both_accounts_placeholder_mid_stream_reclassified_busy(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """A session that served a real playlist moments ago must NOT get
    the non-retryable channel-offline 404 on a both-accounts
    placeholder result — it gets the circuit-open busy shape so the
    Reconnecting auto-retry rides out the decay window. The offline
    verdict IS cached so subsequent retries short-circuit the host
    walk (without this we re-auth every host every ~30s — the
    2026-07-16 rate-limit storm)."""
    _seed_active_session(ACCT_A["id"])
    # Stamp recent playback — the live m3u8 endpoint does this on
    # every successful serve.
    slot.remember_last_m3u8(SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl")

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream) as exc_info:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )

    details = exc_info.value.details or {}
    assert details.get("reason") == "placeholder_during_recent_playback"
    assert details.get("circuit_open") is True
    assert details.get("retry_after_s") == iptv_stream_proxy._RECENT_PLAYBACK_RETRY_AFTER_S
    # Verdict MUST be cached so the next LivePage/refresh retry
    # short-circuits instead of re-walking every auth host
    # (2026-07-16 rate-limit storm fix).
    assert iptv_stream_proxy._check_offline_verdict(STREAM_ID) is not None


async def test_stale_playback_still_surfaces_channel_missing(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Playback older than the trust window doesn't vouch — a channel
    that last served >5 min ago and now 404s on every host surfaces
    the genuine offline 404."""
    _seed_active_session(ACCT_A["id"])
    record = slot._active[ACCT_A["id"]]
    stale_cutoff = (
        time.monotonic() - iptv_stream_proxy._RECENT_PLAYBACK_TRUST_WINDOW_S - 1.0
    )
    record.last_good_m3u8_at = stale_cutoff
    record.last_seen_at = stale_cutoff

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(404, content=b"not found")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        from app.errors import IPTVChannelMissing
        with pytest.raises(IPTVChannelMissing):
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )


async def test_offline_verdict_short_circuit_respects_recent_playback(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """A verdict recorded by some OTHER session's fresh acquire must
    not 404 a session that was streaming this channel moments ago.
    The busy raise happens before any provider call (the handler
    asserts no HTTP traffic)."""
    _seed_active_session(ACCT_A["id"])
    slot.remember_last_m3u8(SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl")
    iptv_stream_proxy._record_offline_verdict(STREAM_ID)

    def handle(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"no provider call expected, got: {request.url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream) as exc_info:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )
    details = exc_info.value.details or {}
    assert details.get("reason") == "placeholder_during_recent_playback"


async def test_last_good_m3u8_age_survives_rotation(
    _two_account_env: None,
) -> None:
    """try_rotate_account clears the replayable body cache (account-
    bound) but must keep last_good_m3u8_at (channel-bound) — the
    reclassification check runs AFTER rotation has already happened."""
    _seed_active_session(ACCT_A["id"])
    slot.remember_last_m3u8(SESSION_ID, b"#EXTM3U\n", "application/vnd.apple.mpegurl")
    assert slot.last_good_m3u8_age(SESSION_ID) is not None

    new_account = await slot.try_rotate_account(SESSION_ID)
    assert new_account == ACCT_B["id"]
    # Body cache cleared by rotation...
    assert slot._active[ACCT_B["id"]].last_m3u8_body is None
    # ...but the channel-was-live-recently fact survives.
    age = slot.last_good_m3u8_age(SESSION_ID)
    assert age is not None and age < 5.0


async def test_provider_458_surfaces_rate_limit_transient(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """458 (connection-limit) must carry circuit_open + retry_after_s —
    not 'other device'. 458 is the ONLY account-wide rate-limit signal on
    this panel; bare 403 is per-host geo (see host_rotation tests)."""
    _seed_active_session(ACCT_A["id"])

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(458, content=b"connection limit reached")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream) as exc_info:
            await iptv_stream_proxy._fetch_with_optional_rotation(
                stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCT_A["id"]
            )
    details = exc_info.value.details or {}
    assert details.get("circuit_open") is True
    assert float(details.get("retry_after_s", 0)) >= 1.0
    assert details.get("reason") == "provider_session_limit"
    assert details.get("upstream_status") == 458
    assert "another device" not in exc_info.value.message.lower()


async def test_cooldown_short_circuits_second_auth_without_upstream(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """After one 458, the next fetch must not hit upstream again."""
    _seed_active_session(ACCT_A["id"])
    upstream_hits = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_hits
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            upstream_hits += 1
            return httpx.Response(458, content=b"connection limit reached")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(IPTVSlotBusyUpstream):
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCT_A["id"],
            )
        assert upstream_hits == 1
        with pytest.raises(IPTVSlotBusyUpstream) as exc_info:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCT_A["id"],
            )
    assert upstream_hits == 1, "cooldown must short-circuit without upstream"
    details = exc_info.value.details or {}
    assert details.get("circuit_open") is True
    assert float(details.get("retry_after_s", 0)) >= 25.0


async def test_session_limit_backoff_grows_with_streak(_two_account_env: None) -> None:
    """Exponential backoff prevents the retry ping-pong loop."""
    slot.report_upstream_458("acct_a")
    assert slot.session_limit_backoff_s("acct_a") == 25.0
    slot.report_upstream_458("acct_a")
    assert slot.session_limit_backoff_s("acct_a") == 50.0
    slot.report_upstream_458("acct_a")
    assert slot.session_limit_backoff_s("acct_a") == 75.0
    slot.report_upstream_458("acct_a")
    assert slot.session_limit_backoff_s("acct_a") == 100.0
    slot.report_upstream_ok("acct_a")
    assert slot.session_limit_backoff_s("acct_a") == 25.0


async def test_placeholder_pressure_does_not_increment_limit_streak(
    _two_account_env: None,
) -> None:
    slot.note_session_pressure("acct_a")
    assert slot.limit_streak("acct_a") == 0
    cooling, _ = slot.is_account_in_cooldown("acct_a")
    assert cooling is True


async def test_hls_poll_serves_stale_past_consecutive_cap_on_cdn_deferred(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """ExoPlayer manifest polls must not 409 after two stale serves when
    CDN-only refresh is deferred — FailFastOnConflict kills the Activity."""
    _seed_active_session(ACCT_A["id"])
    await iptv_stream_proxy._remember_session(
        SESSION_ID,
        cdn_host="http://cdn.example.com",
        stream_id=STREAM_ID,
        account_id=ACCT_A["id"],
        profile_id=PROFILE_ID,
        opened_at=time.time(),
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn.example.com/hls/abc/index.m3u8"
    )
    slot.remember_last_m3u8(
        SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl"
    )
    # Exhaust the normal consecutive-stale cap.
    assert slot.last_m3u8(SESSION_ID, max_age_s=120.0) is not None
    assert slot.last_m3u8(SESSION_ID, max_age_s=120.0) is not None
    assert slot.last_m3u8(SESSION_ID, max_age_s=120.0) is None

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cdn.example.com" in url:
            return httpx.Response(502, content=b"bad gateway")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        resp = await iptv_stream_proxy._serve_session_playlist(
            session_id=SESSION_ID,
            profile_id=PROFILE_ID,
            allow_stale_on_cooldown=True,
            allow_auth_fallback=False,
        )

    assert resp.status_code == 200
    assert resp.headers.get("X-IPTV-Stale") is not None
    assert b"seg1.ts" in resp.body


async def test_hls_poll_emergency_stale_past_max_age_on_cdn_deferred(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Player polls past the re-acquire age must 410 so the frontend
    re-acquires — not serve 10-minute-old playlists (black screen)."""
    _seed_active_session(ACCT_A["id"])
    await iptv_stream_proxy._remember_session(
        SESSION_ID,
        cdn_host="http://cdn.example.com",
        stream_id=STREAM_ID,
        account_id=ACCT_A["id"],
        profile_id=PROFILE_ID,
        opened_at=time.time(),
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn.example.com/hls/abc/index.m3u8"
    )
    slot.remember_last_m3u8(
        SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl"
    )
    record = slot._active[ACCT_A["id"]]
    record.last_good_m3u8_at = time.monotonic() - 700.0

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cdn.example.com" in url:
            return httpx.Response(502, content=b"bad gateway")
        if "/player_api.php" in url:
            return httpx.Response(401)
        if "/live/" in url:
            return httpx.Response(458, content=b"session limit")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        with pytest.raises(HTTPException) as exc_info:
            await iptv_stream_proxy._serve_session_playlist(
                session_id=SESSION_ID,
                profile_id=PROFILE_ID,
                allow_stale_on_cooldown=True,
                allow_auth_fallback=False,
            )

    assert exc_info.value.status_code == 410


async def test_hls_poll_auth_refreshes_when_stale_age_exceeds_threshold(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Prolonged stale serve must trigger a rate-limited auth refresh so
    ExoPlayer gets new CDN segments instead of a frozen playlist."""
    _seed_active_session(ACCT_A["id"])
    await iptv_stream_proxy._remember_session(
        SESSION_ID,
        cdn_host="http://cdn.example.com",
        stream_id=STREAM_ID,
        account_id=ACCT_A["id"],
        profile_id=PROFILE_ID,
        opened_at=time.time(),
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn.example.com/hls/abc/index.m3u8"
    )
    slot.remember_last_m3u8(
        SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl"
    )
    record = slot._active[ACCT_A["id"]]
    record.last_good_m3u8_at = time.monotonic() - 50.0

    auth_calls: list[str] = []
    cdn_calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal cdn_calls
        url = str(request.url)
        if "cdn.example.com" in url:
            cdn_calls += 1
            if cdn_calls == 1:
                return httpx.Response(502, content=b"bad gateway")
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        if "/live/" in url:
            auth_calls.append(url)
            return httpx.Response(
                302,
                headers={"location": "http://cdn.example.com/hls/abc/index.m3u8"},
            )
        if "/player_api.php" in url:
            return httpx.Response(401)
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        resp = await iptv_stream_proxy._serve_session_playlist(
            session_id=SESSION_ID,
            profile_id=PROFILE_ID,
            allow_stale_on_cooldown=True,
            allow_auth_fallback=False,
        )

    assert resp.status_code == 200
    assert resp.headers.get("X-IPTV-Stale") is None
    assert b"seg1.ts" in resp.body
    assert len(auth_calls) == 1


async def test_hls_poll_serves_stale_on_cached_offline_verdict(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """HLS manifest poll must not 404 when a cached offline verdict fires
    but the session still holds a stale playlist (v50 APK death spiral)."""
    _seed_active_session(ACCT_A["id"])
    await iptv_stream_proxy._remember_session(
        SESSION_ID,
        cdn_host="http://cdn.example.com",
        stream_id=STREAM_ID,
        account_id=ACCT_A["id"],
        profile_id=PROFILE_ID,
        opened_at=time.time(),
    )
    slot.remember_last_m3u8(
        SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl"
    )
    record = slot._active[ACCT_A["id"]]
    record.last_good_m3u8_at = time.monotonic() - 50.0
    iptv_stream_proxy._record_offline_verdict(STREAM_ID)

    upstream_calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(str(request.url))
        raise AssertionError("offline verdict must short-circuit upstream")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        resp = await iptv_stream_proxy._serve_session_playlist(
            session_id=SESSION_ID,
            profile_id=PROFILE_ID,
            allow_stale_on_cooldown=True,
            allow_auth_fallback=False,
        )

    assert resp.status_code == 200
    assert b"seg1.ts" in resp.body
    assert resp.headers.get("X-IPTV-Stale") is not None
    assert upstream_calls == []


async def test_hls_poll_auth_refresh_channel_missing_falls_back_to_stale(
    monkeypatch: pytest.MonkeyPatch, _two_account_env: None
) -> None:
    """Stale auth refresh must not propagate IPTVChannelMissing to ExoPlayer."""
    _seed_active_session(ACCT_A["id"])
    await iptv_stream_proxy._remember_session(
        SESSION_ID,
        cdn_host="http://cdn.example.com",
        stream_id=STREAM_ID,
        account_id=ACCT_A["id"],
        profile_id=PROFILE_ID,
        opened_at=time.time(),
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn.example.com/hls/abc/index.m3u8"
    )
    slot.remember_last_m3u8(
        SESSION_ID, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl"
    )
    record = slot._active[ACCT_A["id"]]
    record.last_good_m3u8_at = time.monotonic() - 50.0
    iptv_stream_proxy._record_offline_verdict(STREAM_ID)

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "cdn.example.com" in url:
            return httpx.Response(502, content=b"bad gateway")
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(
            iptv_stream_proxy, "_get_stream_client", lambda: client
        )
        resp = await iptv_stream_proxy._serve_session_playlist(
            session_id=SESSION_ID,
            profile_id=PROFILE_ID,
            allow_stale_on_cooldown=True,
            allow_auth_fallback=False,
        )

    assert resp.status_code == 200
    assert b"seg1.ts" in resp.body
