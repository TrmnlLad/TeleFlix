"""Token-bucket rate limiter — bucket math + path routing.

Post-Bigplans4-followup: per-session keying for /iptv/stream/{segment,
refresh,release}/{sid}. Per-IP for acquire / image / metadata.
"""

from __future__ import annotations

import asyncio

import pytest

from app.config import reset_settings_cache
from app.middleware.rate_limit import (
    _BucketSpec,
    _RateLimiter,
    _route,
    _specs_from_settings,
)


SID_A = "a" * 32  # 32-char hex sentinel
SID_B = "b" * 32


@pytest.fixture(autouse=True)
def _settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force known rate-limit numbers; conftest already clears IPTV envs."""
    monkeypatch.setenv("IPTV_RATE_LIMIT_ACQUIRE_BURST", "5")
    monkeypatch.setenv("IPTV_RATE_LIMIT_ACQUIRE_REFILL_PER_S", "1.0")
    monkeypatch.setenv("IPTV_RATE_LIMIT_SESSION_BURST", "10")
    monkeypatch.setenv("IPTV_RATE_LIMIT_SESSION_REFILL_PER_S", "2.0")
    reset_settings_cache()


# ---------- path routing ----------


def test_route_acquire_is_per_ip() -> None:
    specs = _specs_from_settings()
    decision = _route("/iptv/stream/live/45619.m3u8", specs)
    assert decision is not None
    assert decision.spec.name == "acquire"
    assert decision.extra_key == ""  # purely per-IP


def test_route_segment_is_per_session() -> None:
    specs = _specs_from_settings()
    decision = _route(f"/iptv/stream/segment/{SID_A}/hls/p/f.ts", specs)
    assert decision is not None
    assert decision.spec.name == "session"
    assert decision.extra_key == SID_A


def test_route_refresh_is_per_session() -> None:
    specs = _specs_from_settings()
    decision = _route(f"/iptv/stream/refresh/{SID_A}", specs)
    assert decision is not None
    assert decision.spec.name == "session"
    assert decision.extra_key == SID_A


def test_route_release_is_per_session() -> None:
    specs = _specs_from_settings()
    decision = _route(f"/iptv/stream/release/{SID_A}", specs)
    assert decision is not None
    assert decision.spec.name == "session"
    assert decision.extra_key == SID_A


def test_route_hls_playlist_is_per_session() -> None:
    specs = _specs_from_settings()
    decision = _route(f"/iptv/stream/hls/{SID_A}.m3u8", specs)
    assert decision is not None
    assert decision.spec.name == "session"
    assert decision.extra_key == SID_A


def test_route_image_proxy_is_per_ip() -> None:
    specs = _specs_from_settings()
    decision = _route("/iptv/image-proxy?u=abc", specs)
    assert decision is not None
    assert decision.spec.name == "image"
    assert decision.extra_key == ""


def test_route_metadata_catchall_is_per_ip() -> None:
    specs = _specs_from_settings()
    for path in ("/iptv/auth", "/iptv/categories", "/iptv/epg/now", "/iptv/live"):
        decision = _route(path, specs)
        assert decision is not None, path
        assert decision.spec.name == "metadata"
        assert decision.extra_key == ""


def test_route_unmetered_paths_return_none() -> None:
    specs = _specs_from_settings()
    assert _route("/healthz", specs) is None
    assert _route("/resolve", specs) is None
    assert _route("/profiles", specs) is None
    assert _route("/accounts/public", specs) is None


def test_route_garbage_session_id_falls_back_to_acquire_bucket() -> None:
    """Defense-in-depth: a non-32-hex session_id can't slip into the
    session bucket. Falls through to the per-IP defensive bucket."""
    specs = _specs_from_settings()
    decision = _route("/iptv/stream/segment/not-a-session-id/hls/p/f.ts", specs)
    assert decision is not None
    assert decision.spec.name == "acquire"
    assert decision.extra_key == ""


# ---------- bucket math ----------


def test_burst_then_block() -> None:
    """Acquire bucket: capacity=5 → 6th request blocked."""
    spec = _BucketSpec(name="acquire", capacity=5.0, refill_per_s=1.0)
    limiter = _RateLimiter()

    async def go() -> int:
        ok = 0
        for _ in range(6):
            if await limiter.check("1.2.3.4", spec, ""):
                ok += 1
        return ok

    assert asyncio.run(go()) == 5


async def _drain(
    limiter: _RateLimiter, ip: str, spec: _BucketSpec, extra: str, n: int
) -> int:
    ok = 0
    for _ in range(n):
        if await limiter.check(ip, spec, extra):
            ok += 1
    return ok


def test_separate_ips_have_separate_buckets() -> None:
    spec = _BucketSpec(name="acquire", capacity=3.0, refill_per_s=1.0)
    limiter = _RateLimiter()

    async def go() -> tuple[int, int]:
        a = await _drain(limiter, "1.1.1.1", spec, "", 4)
        b = await _drain(limiter, "2.2.2.2", spec, "", 4)
        return a, b

    a, b = asyncio.run(go())
    assert a == 3 and b == 3


def test_separate_sessions_same_ip_have_separate_buckets() -> None:
    """The whole point of the redesign: two TVs from the same source IP
    must NOT share a bucket once they each have a session_id."""
    spec = _BucketSpec(name="session", capacity=3.0, refill_per_s=1.0)
    limiter = _RateLimiter()

    async def go() -> tuple[int, int]:
        a = await _drain(limiter, "1.1.1.1", spec, SID_A, 4)
        b = await _drain(limiter, "1.1.1.1", spec, SID_B, 4)
        return a, b

    a, b = asyncio.run(go())
    assert a == 3 and b == 3


def test_same_session_drains_one_bucket() -> None:
    spec = _BucketSpec(name="session", capacity=3.0, refill_per_s=1.0)
    limiter = _RateLimiter()

    async def go() -> int:
        return await _drain(limiter, "1.1.1.1", spec, SID_A, 5)

    assert asyncio.run(go()) == 3


def test_specs_read_burst_from_settings() -> None:
    """Sanity: env overrides flow into the running specs."""
    acquire, session, image, metadata = _specs_from_settings()
    assert acquire.capacity == 5.0
    assert session.capacity == 10.0
    assert image.name == "image"
    assert metadata.name == "metadata"
