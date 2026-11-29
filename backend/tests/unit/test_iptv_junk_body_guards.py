"""Regression tests for the 2026-07-19 junk-body poison chain.

A CDN edge mid-flap returned HTTP 200 with a non-playlist body. Nothing
validated body shape, so the junk was served, cached as "last good",
and replayed by every stale-serve path — ExoPlayer hard-error-looped on
``ParserException: Input does not start with the #EXTM3U header``.
Separately, hosts behind an nginx 403 block wall probed "healthy" and
were cached as THE healthy host for 6 hours, burning attempt #1 of
every deadline-bounded host walk.

Guards under test:

  1. ``_is_valid_m3u8_body`` / ``_has_ts_sync`` / ``_segment_body_is_junk``.
  2. Host loop rotates past a CDN that 200s junk (302→CDN path).
  3. Host loop rotates past an auth host that 200s junk (direct path).
  4. ``slot.remember_last_m3u8`` refuses to store junk.
  5. ``_try_stale_playlist_fallback`` refuses to replay a poisoned store.
  6. ``failover._probe`` treats a 403 block wall as unhealthy.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest

from app.api import iptv_stream_proxy
from app.cache.factory import set_cache
from app.cache.memory import MemoryCache
from app.config import get_settings, reset_settings_cache
from app.iptv import failover, slot
from app.profiles import cache as profiles_cache
from app.profiles.cache import Profile

HOST_A = "http://host-a.example.com"
HOST_B = "http://host-b.example.com"
STREAM_ID = 12345
SESSION_ID = "junk-guard-session-aaaaaa"
ACCOUNT_ID = "acct1"

JUNK_HTML = "<html>\n<head><title>403 Forbidden</title></head>\n</html>\n"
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
def _configure_iptv_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_cache(MemoryCache())
    monkeypatch.setenv("IPTV_HOSTS", f"{HOST_A},{HOST_B}")
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        json.dumps([{"id": ACCOUNT_ID, "username": "u", "password": "p"}]),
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
    return httpx.AsyncClient(transport=handler, follow_redirects=False)


def _patch_stream_client(
    monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
) -> None:
    monkeypatch.setattr(iptv_stream_proxy, "_get_stream_client", lambda: client)


# ---------- 1. pure helpers ----------


def test_is_valid_m3u8_body() -> None:
    assert iptv_stream_proxy._is_valid_m3u8_body("#EXTM3U\n#EXT-X-VERSION:3\n")
    assert iptv_stream_proxy._is_valid_m3u8_body("﻿\r\n#EXTM3U\n")
    assert not iptv_stream_proxy._is_valid_m3u8_body("")
    assert not iptv_stream_proxy._is_valid_m3u8_body(JUNK_HTML)
    assert not iptv_stream_proxy._is_valid_m3u8_body('{"error": "busy"}')


def test_has_ts_sync_requires_packet_alignment() -> None:
    real_ts = (b"\x47" + b"\x00" * 187) * 3
    assert iptv_stream_proxy._has_ts_sync(real_ts)
    # Short final segment: single packet, no second sync byte to check.
    assert iptv_stream_proxy._has_ts_sync(b"\x47" + b"\x00" * 100)
    # HTML containing a capital 'G' (0x47) passed the OLD check.
    gateway = b"<html><body>502 Bad Gateway</body></html>" + b" " * 400
    assert not iptv_stream_proxy._has_ts_sync(gateway)
    assert not iptv_stream_proxy._has_ts_sync(b"")


def test_segment_body_is_junk() -> None:
    real_ts = (b"\x47" + b"\x00" * 187) * 3
    assert not iptv_stream_proxy._segment_body_is_junk(
        "/hls/abc/seg1.ts", real_ts, "video/mp2t"
    )
    assert iptv_stream_proxy._segment_body_is_junk(
        "/hls/abc/seg1.ts", JUNK_HTML.encode(), "text/html"
    )
    assert iptv_stream_proxy._segment_body_is_junk("/hls/abc/seg1.ts", b"", "video/mp2t")
    # Non-.ts path: content-type is the only signal.
    assert iptv_stream_proxy._segment_body_is_junk(
        "/hls/abc/seg1.m4s", b"\x00" * 500, "text/html"
    )
    assert not iptv_stream_proxy._segment_body_is_junk(
        "/hls/abc/seg1.m4s", b"\x00" * 500, "video/iso.segment"
    )


# ---------- 2 + 3. host loop rotates past junk 200s ----------


@pytest.mark.anyio
async def test_cdn_junk_200_rotates_to_next_host(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """302→CDN path: host A's CDN 200s an HTML page — rotate to host B,
    never serve or cache the junk."""

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            cdn = "cdn-a" if request.url.host == "host-a.example.com" else "cdn-b"
            return httpx.Response(
                302, headers={"location": f"http://{cdn}.example.com/hls/x/index.m3u8"}
            )
        if request.url.host == "cdn-a.example.com":
            return httpx.Response(
                200, content=JUNK_HTML, headers={"content-type": "text/html"}
            )
        if request.url.host == "cdn-b.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404)

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
        )

    assert cdn_host == "http://cdn-b.example.com"
    assert body.lstrip().startswith("#EXTM3U")
    assert "seg1.ts" in body


@pytest.mark.anyio
async def test_direct_200_junk_rotates_to_next_host(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    """Direct-200 path: host A 200s junk without a redirect — rotate."""

    def handle(request: httpx.Request) -> httpx.Response:
        if "/player_api.php" in request.url.path:
            return httpx.Response(401)
        if "/live/" in request.url.path:
            if request.url.host == "host-a.example.com":
                return httpx.Response(
                    200, content=JUNK_HTML, headers={"content-type": "text/html"}
                )
            return httpx.Response(
                302, headers={"location": "http://cdn-b.example.com/hls/x/index.m3u8"}
            )
        if request.url.host == "cdn-b.example.com":
            return httpx.Response(
                200,
                content=CDN_PLAYLIST_BODY,
                headers={"content-type": "application/vnd.apple.mpegurl"},
            )
        return httpx.Response(404)

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        _patch_stream_client(monkeypatch, client)
        body, _, cdn_host = await iptv_stream_proxy._fetch_and_rewrite_m3u8(
            stream_id=STREAM_ID,
            session_id=SESSION_ID,
            account_id=ACCOUNT_ID,
        )

    assert cdn_host == "http://cdn-b.example.com"
    assert body.lstrip().startswith("#EXTM3U")


# ---------- 4. store guard ----------


@pytest.fixture
async def slot_env(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> AsyncIterator[None]:
    profiles_cache.clear_for_tests()
    profiles_cache._cache.update(
        {
            "living-room": Profile(
                id="living-room",
                name="Living Room",
                account_id=ACCOUNT_ID,
                avatar_color="red",
                preferred_height=None,
            ),
        }
    )
    slot.reset_for_tests()
    yield
    slot.reset_for_tests()
    profiles_cache.clear_for_tests()


@pytest.mark.anyio
async def test_remember_last_m3u8_rejects_junk(slot_env: None) -> None:
    sid, _ = await slot.acquire(stream_id=STREAM_ID, profile_id="living-room")
    slot.remember_last_m3u8(sid, JUNK_HTML.encode(), "text/html")
    assert slot.last_m3u8(sid) is None
    slot.remember_last_m3u8(sid, CDN_PLAYLIST_BODY.encode(), "application/vnd.apple.mpegurl")
    stored = slot.last_m3u8(sid)
    assert stored is not None
    assert stored[0].startswith(b"#EXTM3U")


# ---------- 5. stale serve guard ----------


def test_stale_fallback_drops_poisoned_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        slot, "last_m3u8", lambda *a, **k: (JUNK_HTML.encode(), "text/html", 5.0)
    )
    resp = iptv_stream_proxy._try_stale_playlist_fallback(
        session_id=SESSION_ID,
        stream_id=STREAM_ID,
        allow_auth_fallback=True,
        stale_max_age=60.0,
        ignore_stale_cap=False,
        use_last_good_age=False,
        log_event="iptv_m3u8_serve_stale_on_upstream_error",
    )
    assert resp is None


# ---------- 6. probe treats 403 block wall as unhealthy ----------


@pytest.mark.anyio
async def test_probe_403_is_unhealthy_and_healthy_host_skips_it(
    monkeypatch: pytest.MonkeyPatch, _configure_iptv_env: None
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "host-a.example.com":
            return httpx.Response(403, content=b"<html>403 Forbidden</html>")
        return httpx.Response(511)

    async with _make_stream_client(httpx.MockTransport(handle)) as client:
        settings = get_settings()
        assert await failover._probe(HOST_A, settings, client) is False
        assert await failover._probe(HOST_B, settings, client) is True
        picked = await failover.healthy_host(client, settings=settings)

    assert picked == HOST_B
