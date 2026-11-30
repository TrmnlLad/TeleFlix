"""GPU Lab: command plans, parsers, safety, worker auth, remote dispatch, and a
real ffmpeg session end to end (skipped where ffmpeg is missing)."""

from __future__ import annotations

import asyncio
import shutil
import time
from pathlib import Path

import httpx
import pytest
import respx

from app.config import reset_settings_cache
from app.transcode import ffmpeg_cmd as fc
from app.transcode.gpu import BASE_FIELDS, EXTRA_FIELDS, parse_csv
from app.transcode.manager import (
    SourceRequest,
    TranscodeBadRequest,
    TranscodeManager,
    reset_manager_for_tests,
)
from app.transcode.progress import ProgressParser

# ---------- command plans ----------


def _plan(
    encoder: str,
    ladder: str = "720p",
    source: fc.SourceInput | None = None,
    cuda_filters: bool = True,
    hw_decode: bool = True,
) -> fc.Plan:
    return fc.Plan(
        fc.ENCODERS_BY_NAME[encoder],
        fc.LADDERS[ladder],
        source or fc.url_source("http://x/live.m3u8"),
        Path("/tmp/out"),
        cuda_filters=cuda_filters,
        hw_decode=hw_decode,
    )


def test_nvenc_keeps_frames_on_the_gpu_end_to_end() -> None:
    cmd = fc.build_command("ffmpeg", _plan("h264_nvenc", "abr"))
    joined = " ".join(cmd)
    assert "-hwaccel cuda -hwaccel_output_format cuda" in joined
    assert "scale_cuda=-2:1080" in joined and "scale_cuda=-2:480" in joined
    assert "hwupload_cuda" not in joined  # NVDEC already produced CUDA frames
    assert joined.count("h264_nvenc") == 3  # one decode, three encodes
    assert "split=3" in joined


def test_generated_source_is_uploaded_once_then_stays_on_gpu() -> None:
    cmd = " ".join(fc.build_command("ffmpeg", _plan("h264_nvenc", source=fc.demo_source())))
    assert "-hwaccel cuda" not in cmd  # a lavfi generator cannot be NVDEC-decoded
    assert "-init_hw_device cuda=gpu" in cmd
    assert "format=nv12,hwupload_cuda,split=1" in cmd
    assert "-map 1:a:0" in cmd  # the tone is the second input


def test_nvenc_without_cuda_filters_scales_on_cpu() -> None:
    cmd = " ".join(fc.build_command("ffmpeg", _plan("h264_nvenc", cuda_filters=False)))
    assert "scale_cuda" not in cmd and "-hwaccel cuda" not in cmd
    assert "scale=-2:720" in cmd and "h264_nvenc" in cmd


def test_cpu_plan_and_hevc_uses_fmp4() -> None:
    cpu = " ".join(fc.build_command("ffmpeg", _plan("libx264")))
    assert "libx264" in cpu and "veryfast" in cpu and "mpegts" in cpu
    hevc = " ".join(fc.build_command("ffmpeg", _plan("hevc_nvenc")))
    assert "-hls_segment_type fmp4" in hevc and "init.mp4" in hevc


def test_file_sources_get_an_event_playlist_live_ones_a_window() -> None:
    live = " ".join(fc.build_command("ffmpeg", _plan("libx264")))
    assert "delete_segments" in live and "-hls_list_size 8" in live
    vod = " ".join(fc.build_command("ffmpeg", _plan("libx264", source=fc.file_source("/m/a.mkv"))))
    assert "-hls_playlist_type event" in vod and "-readrate 2" in vod


def test_loop_list_repeats_the_file_and_quotes_it(tmp_path: Path) -> None:
    lst = fc.write_loop_list("/data/it's here.mp4", tmp_path / "loop.ffconcat", 3)
    lines = lst.read_text().splitlines()
    assert lines[0] == "ffconcat version 1.0"
    assert lines[1:] == ["file '/data/it'\\''s here.mp4'"] * 3


def test_looped_source_keeps_zero_copy_without_stream_loop(tmp_path: Path) -> None:
    # -stream_loop + NVDEC kills the CUDA filter graph at the wrap; the concat
    # demuxer loops without resetting the decoder.
    src = fc.looped_file_source(tmp_path / "loop.ffconcat", realtime=True)
    cmd = " ".join(fc.build_command("ffmpeg", _plan("h264_nvenc", source=src)))
    assert "-stream_loop" not in cmd
    assert f"-re -f concat -safe 0 -i {tmp_path / 'loop.ffconcat'}" in cmd
    assert "-hwaccel cuda -hwaccel_output_format cuda" in cmd and "scale_cuda" in cmd
    assert "delete_segments" in cmd  # a live window, like any endless source


# ---------- parsers ----------


def test_progress_parser_reports_on_progress_lines() -> None:
    p = ProgressParser()
    lines = [
        "frame=120",
        "fps=59.8",
        "bitrate=2800.1kbits/s",
        "out_time_us=2000000",
        "drop_frames=1",
        "speed=1.01x",
    ]
    assert all(p.feed(line) is None for line in lines)
    snap = p.feed("progress=continue")
    assert snap and snap.frame == 120 and snap.fps == 59.8 and snap.speed == 1.01
    assert snap.out_time_s == 2.0 and snap.drop_frames == 1 and not snap.ended
    assert p.feed("speed=N/A") is None
    assert p.feed("progress=end").ended


def test_nvidia_smi_csv_parses_including_missing_fields() -> None:
    fields = BASE_FIELDS + EXTRA_FIELDS
    row = "0, NVIDIA GeForce RTX 5070, 576.02, 37, 2048, 12227, 61, 95.3, 22, 5, 3"
    [g] = parse_csv(row, fields)
    assert g.name == "NVIDIA GeForce RTX 5070" and g.memory_total_mib == 12227
    assert g.encoder_percent == 22 and g.encoder_sessions == 3
    [g2] = parse_csv("0, Tesla T4, 535, 0, 1, 15360, 40, [N/A]", BASE_FIELDS)
    assert g2.power_w is None and g2.encoder_percent is None


# ---------- source safety ----------


def test_sources_are_confined(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "clip.mp4").write_bytes(b"x")
    (tmp_path / "secret.mp4").write_bytes(b"x")
    monkeypatch.setenv("TRANSCODE_MEDIA_DIR", str(tmp_path / "lib"))
    monkeypatch.setenv("TRANSCODE_ALLOWED_HOSTS", "cdn.example.org")
    reset_settings_cache()
    m = TranscodeManager()
    base = "http://127.0.0.1:8000"
    src, _ = m.resolve_source(SourceRequest("media", path="clip.mp4"), base)
    assert src.args[-1].endswith("clip.mp4")
    with pytest.raises(TranscodeBadRequest):
        m.resolve_source(SourceRequest("media", path="../secret.mp4"), base)
    with pytest.raises(TranscodeBadRequest):
        m.resolve_source(SourceRequest("url", url="http://169.254.169.254/latest"), base)
    with pytest.raises(TranscodeBadRequest):
        m.resolve_source(SourceRequest("url", url="file:///etc/passwd"), base)
    ok, _ = m.resolve_source(SourceRequest("url", url="https://cdn.example.org/a.m3u8"), base)
    assert "https://cdn.example.org/a.m3u8" in ok.args
    own, _ = m.resolve_source(SourceRequest("url", url="/iptv/stream/hls/abc.m3u8"), base)
    assert "http://127.0.0.1:8000/iptv/stream/hls/abc.m3u8" in own.args


# ---------- API ----------


@pytest.fixture
async def transcode_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCODE_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("TELEFLIX_REPORT_DIR", str(tmp_path / "reports"))
    reset_settings_cache()
    reset_manager_for_tests()
    from app.main import create_app
    from app.transcode.manager import get_manager
    from app.transcode.remote import close_worker

    app = create_app()
    await get_manager().start()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    await get_manager().shutdown()
    await close_worker()
    reset_manager_for_tests()


async def test_worker_token_is_enforced(
    transcode_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TRANSCODE_WORKER_TOKEN", "s3cret-token")
    reset_settings_cache()
    r = await transcode_client.get("/transcode/sessions")
    assert r.status_code == 503 and r.json()["error"]["code"] == "TRANSCODE_UNAVAILABLE"
    r = await transcode_client.get(
        "/transcode/sessions", headers={"X-Teleflix-Worker-Token": "s3cret-token"}
    )
    assert r.status_code == 200


async def test_gpu_requests_go_to_the_remote_worker(
    transcode_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No NVENC here + a worker configured: the session is created on the
    worker with the token, gets a `w-` id, and its segments are relayed."""
    monkeypatch.setenv("TRANSCODE_REMOTE_WORKER", "http://gpu-box:8001")
    monkeypatch.setenv("TRANSCODE_REMOTE_TOKEN", "tok")
    monkeypatch.setenv("TRANSCODE_REMOTE_NAME", "RTX 5070")
    reset_settings_cache()
    from app.transcode.capabilities import Capabilities
    from app.transcode.manager import get_manager

    get_manager()._caps = Capabilities("ffmpeg", "7", [], 0.0)  # no NVENC locally
    remote_session = {
        "id": "abc123",
        "node": "local",
        "label": "Test pattern 1080p60",
        "status": "running",
        "error": None,
        "encoder": "h264_nvenc",
        "family": "nvenc",
        "gpu": True,
        "codec": "h264",
        "ladder": "720p",
        "renditions": ["720p"],
        "pipeline": "NVDEC → scale_cuda → NVENC",
        "playlist": "/transcode/sessions/abc123/files/master.m3u8",
        "created_at": 1.0,
        "uptime_s": 1.0,
        "fps": 60.0,
        "speed": 1.0,
        "frames": 60,
        "dropped_frames": 0,
        "bitrate_kbps": 3000.0,
        "cpu_percent": 4.0,
        "attempts": 1,
    }
    with respx.mock(assert_all_called=False) as mock:
        create = mock.post("http://gpu-box:8001/transcode/sessions").mock(
            return_value=httpx.Response(201, json=remote_session)
        )
        mock.get("http://gpu-box:8001/transcode/sessions/abc123/files/720p/seg_00001.ts").mock(
            return_value=httpx.Response(200, content=b"TSDATA")
        )
        r = await transcode_client.post(
            "/transcode/sessions", json={"encoder": "gpu", "source": {"kind": "demo"}}
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["id"] == "w-abc123" and body["node"] == "RTX 5070"
        assert body["playlist"] == "/transcode/sessions/w-abc123/files/master.m3u8"
        assert create.calls[0].request.headers["X-Teleflix-Worker-Token"] == "tok"
        seg = await transcode_client.get("/transcode/sessions/w-abc123/files/720p/seg_00001.ts")
        assert seg.status_code == 200 and seg.content == b"TSDATA"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
async def test_cpu_demo_session_end_to_end(transcode_client: httpx.AsyncClient) -> None:
    """A real ffmpeg process: create, play the playlist, see it in stats and
    Prometheus metrics, stop it."""
    r = await transcode_client.post(
        "/transcode/sessions",
        json={
            "encoder": "cpu",
            "ladder": "480p",
            "source": {"kind": "demo", "fps": 30, "height": 480},
        },
    )
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["status"] == "running" and s["encoder"] == "libx264"
    master = await transcode_client.get(s["playlist"])
    assert master.status_code == 200 and "#EXT-X-STREAM-INF" in master.text
    variant = await transcode_client.get(f"/transcode/sessions/{s['id']}/files/480p/index.m3u8")
    seg_name = next(line for line in variant.text.splitlines() if line.endswith(".ts"))
    seg = await transcode_client.get(f"/transcode/sessions/{s['id']}/files/480p/{seg_name}")
    assert seg.status_code == 200 and len(seg.content) > 1000
    await asyncio.sleep(1.2)
    stats = (await transcode_client.get("/transcode/stats")).json()
    assert stats["totals"]["active_cpu"] == 1
    metrics = (await transcode_client.get("/metrics")).text
    assert 'teleflix_transcode_sessions{encoder="libx264"} 1.0' in metrics
    assert "teleflix_host_cpu_percent" in metrics
    stopped = (await transcode_client.delete(f"/transcode/sessions/{s['id']}")).json()
    assert stopped["status"] == "ended"
    bad = await transcode_client.get(f"{s['playlist']}/../../../etc/passwd")
    assert bad.status_code == 404


def test_vod_url_source_reads_ahead_into_a_seekable_playlist() -> None:
    src = fc.url_source("http://h/x.m3u8", vod=True)
    assert not src.live
    assert src.args[:4] == ("-readrate", "4", "-readrate_initial_burst", "30")
    live = fc.url_source("http://h/x.m3u8")
    assert live.live and "-readrate" not in live.args


def test_best_variant_picks_highest_bandwidth_on_same_origin() -> None:
    from app.transcode.router import pick_best_variant

    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=662499,RESOLUTION=888x480\nindex-f1.m3u8\n"
        "#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=2464766,RESOLUTION=1920x1036\nindex-f3.m3u8?t=1\n"
        "#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1408592,RESOLUTION=1336x720\nindex-f2.m3u8\n"
    )
    url = "http://127.0.0.1:8001/cuevana/stream/abc/playlist.m3u8"
    assert pick_best_variant(master, url) == "/cuevana/stream/abc/index-f3.m3u8?t=1"
    assert pick_best_variant("#EXTM3U\n#EXTINF:4,\nseg1.ts\n", url) is None
    offsite = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nhttps://evil.example/x.m3u8\n"
    assert pick_best_variant(offsite, url) is None


def test_hls_sources_accept_extensionless_segments() -> None:
    args = fc.url_source("http://h/x.m3u8").args
    assert args[args.index("-extension_picky") + 1] == "0"
    assert "-extension_picky" not in fc.url_source("http://h/movie.mp4").args


def test_playlists_are_written_atomically() -> None:
    for src in (fc.url_source("http://h/x.m3u8"), fc.url_source("http://h/x.m3u8", vod=True)):
        cmd = fc.build_command("ffmpeg", _plan("libx264", source=src))
        assert "temp_file" in cmd[cmd.index("-hls_flags") + 1]
    args = fc.url_source("http://h/x.m3u8").args
    assert args[args.index("-seg_max_retry") + 1] == "5"


# ---------- disk capacity ----------


def _session(m: TranscodeManager, tmp_path: Path, sid: str, *, active: bool, idle: float = 0.0):
    from app.transcode.capabilities import EncoderStatus
    from app.transcode.manager import Session

    out = tmp_path / sid
    (out / "720p").mkdir(parents=True)
    s = Session(
        id=sid, label=sid, encoder=EncoderStatus("libx264", "cpu", "h264", True, True),
        ladder="720p", codec="h264", plan=_plan("libx264"), out_dir=out,
    )
    s.status = "running" if active else "ended"
    s.ended_mono = None if active else time.monotonic() - 1
    s.last_access = time.monotonic() - idle
    m.sessions[sid] = s
    return s


def test_low_disk_evicts_finished_sessions_before_running_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    m = TranscodeManager()
    m.work_dir = tmp_path
    done = _session(m, tmp_path, "done", active=False)
    idle = _session(m, tmp_path, "idle", active=True, idle=300)
    busy = _session(m, tmp_path, "busy", active=True, idle=1)
    frees = iter([0, 0, 10**12])  # still low after evicting `done`, fine after `idle`
    monkeypatch.setattr(m, "free_bytes", lambda: next(frees, 10**12))
    assert asyncio.run(m.ensure_space(1)) is True
    assert "done" not in m.sessions and not done.out_dir.exists()
    assert idle.status == "failed" and "disk" in (idle.error or "")
    assert busy.status == "running"


def test_new_session_refused_when_disk_cannot_be_freed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.transcode.manager import TranscodeCapacity

    m = TranscodeManager()
    m.work_dir = tmp_path
    monkeypatch.setattr(m, "free_bytes", lambda: 0)
    with pytest.raises(TranscodeCapacity):
        asyncio.run(m.create(SourceRequest(kind="demo"), self_base="http://x"))


def test_empty_playlist_with_segments_fails_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    m = TranscodeManager()
    m.work_dir = tmp_path
    monkeypatch.setattr(m, "free_bytes", lambda: 10**12)
    s = _session(m, tmp_path, "s1", active=True)
    (s.out_dir / "720p" / "index.m3u8").write_bytes(b"")
    (s.out_dir / "720p" / "seg_00001.ts").write_bytes(b"")
    asyncio.run(m.reap())
    assert s.status == "running"  # one tick could be a coincidence
    asyncio.run(m.reap())
    assert s.status == "failed" and "disk" in (s.error or "")
