"""Unit tests for the host-rotation loop in `_fetch_and_rewrite_m3u8`.

Specifically tests the fix for the false-offline bug: a single sticky
host occasionally enters a "serve-placeholders" mode for healthy
channels (CDN edge / load-balancer hiccup). Before this fix, that
host's verdict was trusted and `IPTVChannelMissing` was raised,
showing the user "channel unavailable" on a channel that was actually
live and would have served fine from any other host.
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
from app.errors import IPTVChannelMissing, IPTVSlotBusyUpstream
from app.iptv import failover, slot

_REAL_SEGMENT_PROBE = iptv_stream_proxy._probe_upstream_segment


HOST_A = "http://host-a.example.com"
HOST_B = "http://host-b.example.com"
HOST_C = "http://host-c.example.com"
STREAM_ID = 12345
SESSION_ID = "test-session-id-aaaaaa-bbbbbb"
ACCOUNT_ID = "acct1"

# Provider responses we synthesize for the upstream auth-host hit.
PLACEHOLDER_BODY = (
    "#EXTM3U\n"
    "#EXT-X-VERSION:3\n"
    "#EXT-X-TARGETDURATION:15\n"
    "#EXT-X-MEDIA-SEQUENCE:0\n"
    "#EXTINF:15.0,\n"
    "black.ts\n"
    "#EXT-X-ENDLIST\n"
)
# Real CDN-side playlist body we return after following the 302.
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
def _configure_iptv_env(
    monkeypatch: pytest.MonkeyPatch,
    memory_cache_installed: MemoryCache,
) -> Iterator[None]:
    """Configure 3 hosts + 1 account, install a memory cache, reset
    failover/slot module state."""
    monkeypatch.setenv("IPTV_HOSTS", f"{HOST_A},{HOST_B},{HOST_C}")
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        json.dumps(
            [{"id": ACCOUNT_ID, "username": "u", "password": "p"}]
        ),
    )
    reset_settings_cache()
    failover.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    yield
    failover.reset_for_tests()
    slot.reset_circuits_for_tests()
    iptv_stream_proxy.reset_for_tests()
    reset_settings_cache()


def _make_stream_client(handler: httpx.MockTransport) -> httpx.AsyncClient:
    """Mirror the production keep-alive-off / follow_redirects=False
    settings — we want to observe the 302 ourselves."""
    return httpx.AsyncClient(transport=handler, follow_redirects=False)


def _patch_stream_client(
    monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
) -> None:
    """Replace the module-level singleton getter so _fetch_and_rewrite_m3u8
    uses our mock-transport client. We patch the getter rather than the
    global so the failover.healthy_host probe (which is given the same
    client) sees the same mock transport."""
    monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)


async def test_first_host_returns_valid_m3u8_no_rotation(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Steady-state: host A returns a valid 302 → CDN → playlist.
    Loop executes exactly once. No extra calls, no rotation."""
    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/player_api.php" in url:
            return httpx.Response(401)  # probe — host alive
        if "host-a.example.com" in url and "/live/" in url:
            auth_calls_per_host[HOST_A] = auth_calls_per_host.get(HOST_A, 0) + 1
            return httpx.Response(
                302,
                headers={"location": "http://cdn-a.example.com/hls/abc123/index.m3u8"},
            )
        if "cdn-a.example.com" in url:
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, ct, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
        )

    assert "seg1.ts" in body  # segment URLs rewritten
    assert cdn_host == "http://cdn-a.example.com"
    assert ct.startswith("application/vnd.apple.mpegurl")
    # Exactly one auth-host hit — no rotation.
    assert auth_calls_per_host == {HOST_A: 1}


async def test_first_host_placeholder_rotates_to_second_host(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Host A returns the offline placeholder. Loop invalidates A,
    rotates to host B which returns a valid 302 → success.
    The user's "channel unavailable on a live channel" symptom is
    exactly this scenario."""
    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        host_key = f"{request.url.scheme}://{request.url.host}"
        if "/player_api.php" in request.url.path:
            # Every host responds to the credential-less probe.
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls_per_host[host_key] = (
                auth_calls_per_host.get(host_key, 0) + 1
            )
            if request.url.host == "host-a.example.com":
                # A serves the placeholder — should trigger rotation.
                return httpx.Response(
                    200,
                    content=PLACEHOLDER_BODY,
                    headers={"content-type": "application/vnd.apple.mpegurl"},
                )
            if request.url.host == "host-b.example.com":
                return httpx.Response(
                    302,
                    headers={
                        "location": "http://cdn-b.example.com/hls/zzz/index.m3u8"
                    },
                )
        if request.url.host == "cdn-b.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
        )

    assert cdn_host == "http://cdn-b.example.com"
    assert "seg1.ts" in body
    # Both A and B got the auth call; A returned placeholder and we
    # rotated without invalidating the host (offline channel ≠ sick host).
    assert auth_calls_per_host.get(HOST_A) == 1
    assert auth_calls_per_host.get(HOST_B) == 1
    assert not failover._is_skipped(HOST_A)
    assert not failover._is_skipped(HOST_B)


async def test_all_hosts_sticky_skipped_loop_still_tries_each_one(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Regression for the 2026-05-25 03:35 UTC false IPTV_CHANNEL_MISSING.

    When every configured host is already in the 90s sticky-skip window
    (from earlier failures in the same session), ``healthy_host`` falls
    back to the SAME skipped host on every call — and the rotation loop
    would previously break after one iteration because ``host in
    tried_hosts`` was true. Result: false ``IPTV_CHANNEL_MISSING`` with
    ``hosts_tried: 1`` even though hosts B and C were never asked.

    The fix: iterate the full configured host list directly inside the
    loop, ignoring sticky-skip state for THIS rotation. Each host
    gets exactly one shot per request, and if any one of them serves
    a valid 302 the user keeps watching.
    """
    # Pre-invalidate every host so healthy_host hits its
    # fallback-to-skipped branch and would otherwise hand back HOST_A
    # on every call.
    import time as _time
    failover._invalidated_until.update(
        {
            HOST_A: _time.monotonic() + 60.0,
            HOST_B: _time.monotonic() + 60.0,
            HOST_C: _time.monotonic() + 60.0,
        }
    )

    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        host_key = f"{request.url.scheme}://{request.url.host}"
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls_per_host[host_key] = (
                auth_calls_per_host.get(host_key, 0) + 1
            )
            # HOST_A returns placeholder (the host healthy_host keeps
            # picking). HOST_B serves a valid 302 — proving the loop
            # actually iterated past HOST_A despite the sticky-skip.
            if request.url.host == "host-a.example.com":
                return httpx.Response(
                    200,
                    content=PLACEHOLDER_BODY,
                    headers={"content-type": "application/vnd.apple.mpegurl"},
                )
            if request.url.host == "host-b.example.com":
                return httpx.Response(
                    302,
                    headers={
                        "location": "http://cdn-b.example.com/hls/yy/idx.m3u8"
                    },
                )
        if "cdn-b.example.com" in str(request.url):
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID, session_id=SESSION_ID, account_id=ACCOUNT_ID
        )

    # HOST_A tried once and rotated past; HOST_B tried and succeeded.
    # Before the fix, only HOST_A would have been tried.
    assert auth_calls_per_host.get(HOST_A) == 1
    assert auth_calls_per_host.get(HOST_B) == 1
    assert cdn_host == "http://cdn-b.example.com"
    assert "seg1.ts" in body


async def test_all_hosts_placeholder_raises_channel_offline(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Placeholder on every host is channel-offline, not account rate-limit."""
    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        host_key = f"{request.url.scheme}://{request.url.host}"
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls_per_host[host_key] = (
                auth_calls_per_host.get(host_key, 0) + 1
            )
            return httpx.Response(
                200,
                content=PLACEHOLDER_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        with pytest.raises(IPTVChannelMissing) as ei:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCOUNT_ID,
            )

    assert auth_calls_per_host == {HOST_A: 1, HOST_B: 1, HOST_C: 1}
    details: dict[str, Any] = ei.value.details or {}
    assert details.get("reason") == "all_hosts_offline"


async def test_placeholder_plus_geo_403_is_channel_offline_not_account_limit(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Placeholder(200) + per-host 403 with NO 458 = channel off-air.

    This is the 2026-07-16 poisoning regression: a dead channel returning
    placeholder on some hosts and geo-403 on others must raise a
    channel-specific ``IPTVChannelMissing`` and MUST NOT arm the
    account-wide cooldown (which was short-circuiting every other healthy
    channel for 25-50s). ``active_cons`` was 0 the whole time upstream.
    """
    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            if request.url.host == "host-a.example.com":
                return httpx.Response(
                    200,
                    content=PLACEHOLDER_BODY,
                    headers={"content-type": "application/vnd.apple.mpegurl"},
                )
            return httpx.Response(403, content=b"geo blocked")
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        with pytest.raises(IPTVChannelMissing) as ei:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCOUNT_ID,
            )

    details: dict[str, Any] = ei.value.details or {}
    assert details.get("reason") == "all_hosts_offline"
    # THE CRITICAL ASSERTION: a dead channel never poisons the account.
    assert slot.is_account_rate_limited(ACCOUNT_ID)[0] is False


async def test_provider_458_arms_account_cooldown_and_stops_walk(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """A real 458 (connection-limit) is the ONLY account-wide signal.

    It must arm the account cooldown and abort the walk immediately —
    trying more hosts on the same over-limit account would just 458 again.
    """
    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        host_key = f"{request.url.scheme}://{request.url.host}"
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls_per_host[host_key] = (
                auth_calls_per_host.get(host_key, 0) + 1
            )
            return httpx.Response(458, content=b"connection limit reached")
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        with pytest.raises(IPTVSlotBusyUpstream) as ei:
            await iptv_stream_proxy._fetch_and_rewrite_m3u8(
                stream_id=STREAM_ID,
                session_id=SESSION_ID,
                account_id=ACCOUNT_ID,
            )

    # First host 458s → stop. Never walk B or C on the same account.
    assert auth_calls_per_host == {HOST_A: 1}
    details: dict[str, Any] = ei.value.details or {}
    assert details.get("reason") == "provider_session_limit"
    assert details.get("circuit_open") is True
    assert slot.is_account_rate_limited(ACCOUNT_ID)[0] is True


async def test_segment_probe_failure_rotates_to_next_host(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """A host can return a valid-looking m3u8 while its CDN edge serves
    unreachable segments (black-screen symptom). The segment probe must
    rotate to the next host instead of returning a false-positive 200."""
    monkeypatch.setattr(
        iptv_stream_proxy, "_probe_upstream_segment", _REAL_SEGMENT_PROBE
    )
    auth_calls_per_host: dict[str, int] = {}

    def handle(request: httpx.Request) -> httpx.Response:
        from tests.conftest import iptv_mock_upstream_segment

        seg = iptv_mock_upstream_segment(request)
        if seg is not None and request.url.host == "cdn-b.example.com":
            return seg
        if seg is not None:
            return httpx.Response(504, content=b"edge dead")
        host_key = f"{request.url.scheme}://{request.url.host}"
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            auth_calls_per_host[host_key] = (
                auth_calls_per_host.get(host_key, 0) + 1
            )
            if request.url.host == "host-a.example.com":
                return httpx.Response(
                    302,
                    headers={
                        "location": "http://cdn-a.example.com/hls/dead/index.m3u8"
                    },
                )
            if request.url.host == "host-b.example.com":
                return httpx.Response(
                    302,
                    headers={
                        "location": "http://cdn-b.example.com/hls/live/index.m3u8"
                    },
                )
        if request.url.host == "cdn-a.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        if request.url.host == "cdn-b.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
            validate_segments=True,
        )

    assert cdn_host == "http://cdn-b.example.com"
    assert auth_calls_per_host[HOST_A] == 1
    assert auth_calls_per_host[HOST_B] == 1
    assert "seg1.ts" in body


async def test_validate_segments_skips_cached_cdn_fast_path(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Re-acquire with validate_segments must not trust a cached CDN URL
    that previously passed m3u8 but whose segments are dead."""
    import time as _time

    slot._active.clear()
    now = _time.monotonic()
    slot._active[ACCOUNT_ID] = slot.ActiveStream(
        session_id=SESSION_ID,
        stream_id=STREAM_ID,
        account_id=ACCOUNT_ID,
        profile_id="bedroom",
        opened_at=now,
        last_seen_at=now,
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn-dead.example.com/hls/stale/index.m3u8"
    )
    cdn_hits: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        from tests.conftest import iptv_mock_upstream_segment

        seg = iptv_mock_upstream_segment(request)
        if seg is not None:
            return seg
        url = str(request.url)
        if "cdn-dead.example.com" in url:
            cdn_hits.append(url)
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        if "/player_api.php" in url:
            return httpx.Response(401)
        if request.url.host == "host-a.example.com":
            return httpx.Response(
                302,
                headers={
                    "location": "http://cdn-live.example.com/hls/live/index.m3u8"
                },
            )
        if request.url.host == "cdn-live.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        monkeypatch.setattr(
            iptv_stream_proxy, "_probe_upstream_segment", _REAL_SEGMENT_PROBE
        )
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
            validate_segments=True,
        )

async def test_cached_cdn_skipped_after_segment_fail_streak(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """After segment delivery fails, m3u8 polls must not trust the CDN cache."""
    import time as _time

    slot._active.clear()
    now = _time.monotonic()
    slot._active[ACCOUNT_ID] = slot.ActiveStream(
        session_id=SESSION_ID,
        stream_id=STREAM_ID,
        account_id=ACCOUNT_ID,
        profile_id="bedroom",
        opened_at=now,
        last_seen_at=now,
    )
    slot.set_cached_cdn_m3u8_url(
        SESSION_ID, "http://cdn-dead.example.com/hls/stale/index.m3u8"
    )
    slot.record_segment_failure(SESSION_ID)
    slot.record_segment_failure(SESSION_ID)
    cdn_hits: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        from tests.conftest import iptv_mock_upstream_segment

        seg = iptv_mock_upstream_segment(request)
        if seg is not None:
            return seg
        url = str(request.url)
        if "cdn-dead.example.com" in url:
            cdn_hits.append(url)
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        if "/player_api.php" in url:
            return httpx.Response(401)
        if request.url.host == "host-a.example.com":
            return httpx.Response(
                302,
                headers={
                    "location": "http://cdn-live.example.com/hls/live/index.m3u8"
                },
            )
        if request.url.host == "cdn-live.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404, content=b"unexpected")

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        monkeypatch.setattr(
            iptv_stream_proxy, "_probe_upstream_segment", _REAL_SEGMENT_PROBE
        )
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
        )

    assert cdn_hits == []
    assert cdn_host == "http://cdn-live.example.com"
    assert slot.segment_fail_streak(SESSION_ID) == 0
    assert "seg1.ts" in body
