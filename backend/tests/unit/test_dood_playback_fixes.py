"""Regression tests for series 95314 S3E5 (2026-12-22): a dood CDN node got
learned as Worker-routed and every play 403'd; slow resolves hit CF's 524."""

from __future__ import annotations

import asyncio

import pytest

from app.api import cuevana
from app.extractors import cf_proxy
from app.extractors.cuevana import registry
from app.extractors.cuevana.base import ExtractedStream, ExtractorError

DOOD = "https://s822nfg.cloudatacdn.com/abc/xyz?token=t&expiry=1"


def test_dood_cdn_is_never_worker_routed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEFLIX_CF_PROXY", "https://w.example.workers.dev")
    assert cf_proxy.mark_blocked(DOOD) is False
    assert not cf_proxy.should_proxy(DOOD)
    assert not cf_proxy.can_proxy(DOOD)
    assert cf_proxy.via_worker(DOOD) is None
    assert cf_proxy.proxify(DOOD) == DOOD


def test_runtime_learned_host_can_be_unlearned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEFLIX_CF_PROXY", "https://w.example.workers.dev")
    url = "https://cdn.some-new-alias.example/seg.ts"
    assert cf_proxy.mark_blocked(url)
    assert cf_proxy.is_runtime_learned(url) and cf_proxy.should_proxy(url)
    assert cf_proxy.unmark_blocked(url)
    assert not cf_proxy.should_proxy(url)
    assert not cf_proxy.unmark_blocked("https://netu.tv/x")  # static list untouched


def _stream(provider: str, kind: str = "mp4") -> ExtractedStream:
    return ExtractedStream(url=f"https://{provider}.example/v", kind=kind, referer="r", provider=provider)


def test_failover_skips_unplayable_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    async def dood(url, client):  # noqa: ANN001
        return _stream("doodstream")

    async def wish(url, client):  # noqa: ANN001
        return _stream("streamwish", "hls")

    monkeypatch.setitem(registry.EXTRACTORS, "doodstream", dood)
    monkeypatch.setitem(registry.EXTRACTORS, "streamwish", wish)

    async def verify(s: ExtractedStream) -> None:
        if s.provider == "doodstream":
            raise ExtractorError("not playable")

    stream, tried = asyncio.run(registry.extract_with_failover(
        [("doodstream", "d"), ("streamwish", "w")], None, max_attempts=4, verify=verify))
    assert stream.provider == "streamwish"
    assert tried == ["doodstream", "streamwish"]


def test_verify_playable_rejects_403(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe(url, **kw):  # noqa: ANN001
        return 403

    monkeypatch.setattr(cuevana, "probe_progressive", probe)
    with pytest.raises(ExtractorError):
        asyncio.run(cuevana._verify_playable(_stream("doodstream")))
    asyncio.run(cuevana._verify_playable(_stream("streamwish", "hls")))  # HLS never probed


def test_slow_resolve_returns_202_then_shares_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    done = cuevana.CuevanaResolveResponse(
        stream_url="/cuevana/stream/x/segment", kind="mp4", provider_used="doodstream",
        source="cuevana", upstream_host=None, providers_tried=["doodstream"])

    async def slow(**kw):  # noqa: ANN003
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        return done

    class _NoCache:
        async def get(self, k):  # noqa: ANN001
            return None

    monkeypatch.setattr(cuevana, "_do_resolve", slow)
    monkeypatch.setattr(cuevana, "get_cache", lambda: _NoCache())
    monkeypatch.setattr(cuevana, "RESOLVE_WAIT_S", 0.05)

    async def run() -> None:
        first = await cuevana._resolve_from_embeds(cache_key="k")
        assert first.status_code == 202
        monkeypatch.setattr(cuevana, "RESOLVE_WAIT_S", 5.0)
        second = await cuevana._resolve_from_embeds(cache_key="k")
        assert second is done

    asyncio.run(run())
    assert calls == 1
