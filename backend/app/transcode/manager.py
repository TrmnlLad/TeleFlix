"""Live transcode sessions: start, watch, serve, reap.

A session is one ffmpeg process writing HLS into its own directory. The
manager:

* picks the encoder (best working NVENC, else VideoToolbox, else CPU, or
  exactly what the caller asked for, so the GPU Lab can run CPU and GPU side
  by side on the same source);
* falls back from GPU decode to CPU decode + GPU upload when NVDEC rejects
  a source, so an odd codec costs one retry instead of a failed session;
* enforces a concurrency cap (GeForce drivers allow 8 NVENC sessions);
* reaps sessions nobody is watching, and cleans their segments up;
* tracks per-process CPU with psutil, which is what makes the CPU vs GPU
  comparison measurable rather than anecdotal.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import psutil

from app.config import get_settings
from app.errors import ScraperError
from app.logging_config import get_logger
from app.transcode.capabilities import Capabilities, EncoderStatus, find_ffmpeg, probe
from app.transcode.ffmpeg_cmd import (
    ENCODERS_BY_NAME,
    LADDERS,
    Plan,
    SourceInput,
    build_command,
    demo_source,
    file_source,
    url_source,
)
from app.transcode.progress import Progress, ProgressParser

log = get_logger(__name__)

READY_TIMEOUT_S = 15.0
#: An exit this soon after start with GPU decode on is treated as "NVDEC
#: could not handle this source" and retried with CPU decode.
EARLY_EXIT_S = 6.0
#: Ended sessions stay listed (with their final stats) this long.
KEEP_ENDED_S = 60.0
#: A paused movie is not an abandoned one: VOD sessions survive 20 idle minutes.
VOD_IDLE_S = 20 * 60.0


class TranscodeUnavailable(ScraperError):
    code = "TRANSCODE_UNAVAILABLE"
    status_code = 503


class TranscodeCapacity(ScraperError):
    code = "TRANSCODE_CAPACITY"
    status_code = 429


class TranscodeBadRequest(ScraperError):
    code = "TRANSCODE_BAD_REQUEST"
    status_code = 422


class TranscodeNotFound(ScraperError):
    code = "TRANSCODE_NOT_FOUND"
    status_code = 404


class TranscodeFailed(ScraperError):
    code = "TRANSCODE_FAILED"
    status_code = 502


EncoderChoice = str  # "auto" | "gpu" | "cpu" | an ffmpeg encoder name
Status = Literal["starting", "running", "ended", "failed"]


@dataclass
class SourceRequest:
    kind: Literal["demo", "media", "url"]
    url: str | None = None
    path: str | None = None
    fps: int = 60
    height: int = 1080
    vod: bool = False


@dataclass
class Session:
    id: str
    label: str
    encoder: EncoderStatus
    ladder: str
    codec: str
    plan: Plan
    out_dir: Path
    created_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.monotonic)
    status: Status = "starting"
    error: str | None = None
    proc: asyncio.subprocess.Process | None = None
    ps: psutil.Process | None = None
    progress: Progress = field(default_factory=Progress)
    stderr_tail: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    cpu_percent: float = 0.0
    hw_decode: bool = True
    attempts: int = 0
    started_mono: float = field(default_factory=time.monotonic)
    ended_mono: float | None = None
    vod: bool = False
    stopped: bool = False  # ended by the client (DELETE), not by finishing
    empty_ticks: int = 0  # consecutive reaper ticks with an empty playlist
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.status in ("starting", "running")

    def public(self) -> dict[str, Any]:
        p = self.progress
        return {
            "id": self.id,
            "node": "local",
            "label": self.label,
            "status": self.status,
            "error": self.error,
            "encoder": self.encoder.name,
            "family": self.encoder.family,
            "gpu": self.encoder.family != "cpu",
            "codec": self.codec,
            "ladder": self.ladder,
            "renditions": [r.name for r in self.plan.ladder],
            "pipeline": pipeline_name(self),
            "playlist": f"/transcode/sessions/{self.id}/files/master.m3u8",
            "created_at": self.created_at,
            "uptime_s": round(time.monotonic() - self.started_mono, 1),
            "fps": round(p.fps, 1),
            "speed": round(p.speed, 3),
            "frames": p.frame,
            "dropped_frames": p.drop_frames,
            "bitrate_kbps": round(p.bitrate_kbps, 1),
            "cpu_percent": round(self.cpu_percent, 1),
            "attempts": self.attempts,
            "vod": self.vod,
            "out_time_s": round(p.out_time_s, 1),
        }


def pipeline_name(s: Session) -> str:
    if s.encoder.family == "nvenc":
        if not s.plan.cuda_filters:
            return "cpu-decode → cpu-scale → NVENC"
        if s.hw_decode and s.plan.source.decodable_on_gpu:
            return "NVDEC → scale_cuda → NVENC (zero-copy)"
        return "cpu-decode → hwupload → scale_cuda → NVENC"
    if s.encoder.family == "videotoolbox":
        return "cpu-decode → cpu-scale → VideoToolbox"
    return f"cpu-decode → cpu-scale → {s.encoder.name}"


class TranscodeManager:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self._caps: Capabilities | None = None
        self._caps_lock = asyncio.Lock()
        self._reaper: asyncio.Task[None] | None = None
        self.work_dir = self._work_dir()
        self.started_total: dict[str, int] = {}
        self.failed_total: dict[str, int] = {}
        psutil.cpu_percent(None)  # prime the system-wide sampler

    # ── setup ───────────────────────────────────────────────────────────
    @staticmethod
    def _work_dir() -> Path:
        configured = get_settings().transcode_work_dir
        base = (
            Path(configured) if configured else Path(tempfile.gettempdir()) / "teleflix-transcode"
        )
        return base

    async def start(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)  # leftovers from a crash
        self.work_dir.mkdir(parents=True, exist_ok=True)
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_loop(), name="transcode-reaper")

    async def shutdown(self) -> None:
        if self._reaper:
            self._reaper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper
            self._reaper = None
        for s in list(self.sessions.values()):
            await self._kill(s)
            self._cleanup(s)
        self.sessions.clear()

    async def capabilities(self, refresh: bool = False) -> Capabilities:
        async with self._caps_lock:
            if self._caps is None or refresh:
                ffmpeg = find_ffmpeg(get_settings().transcode_ffmpeg_path)
                self._caps = await asyncio.to_thread(probe, ffmpeg)
                log.info(
                    "transcode_capabilities",
                    ffmpeg=ffmpeg,
                    working=[e.name for e in self._caps.working()],
                )
            return self._caps

    # ── choosing ────────────────────────────────────────────────────────
    async def choose_encoder(self, choice: EncoderChoice, codec: str) -> EncoderStatus:
        caps = await self.capabilities()
        if not caps.ffmpeg:
            raise TranscodeUnavailable("ffmpeg is not installed on the server")
        configured = get_settings().transcode_encoder
        if choice in ENCODERS_BY_NAME:
            st = caps.find(choice)
            if not st or not st.working:
                raise TranscodeBadRequest(
                    f"encoder {choice} does not work on this machine",
                    details={"error": st.error if st else "not compiled in"},
                )
            return st
        if choice == "cpu":
            st = caps.best("cpu", codec)
        elif choice == "gpu":
            st = caps.best("nvenc", codec) or caps.best("videotoolbox", codec)
            if st is None:
                raise TranscodeBadRequest(
                    f"no working GPU encoder for {codec} on this machine",
                    details={"working": [e.name for e in caps.working()]},
                )
        else:  # auto
            st = caps.best(configured if configured != "auto" else "auto", codec)
        if st is None:
            raise TranscodeBadRequest(f"no working encoder for {codec}")
        return st

    def resolve_source(self, req: SourceRequest, self_base: str) -> tuple[SourceInput, str]:
        settings = get_settings()
        if req.kind == "demo":
            fps = 60 if req.fps not in (24, 25, 30, 50, 60) else req.fps
            height = req.height if req.height in (480, 720, 1080, 1440, 2160) else 1080
            width = height * 16 // 9
            return demo_source(width, height, fps), f"Test pattern {height}p{fps}"
        if req.kind == "media":
            if not settings.transcode_media_dir:
                raise TranscodeBadRequest("no media library configured (TRANSCODE_MEDIA_DIR)")
            root = Path(settings.transcode_media_dir).resolve()
            target = (root / (req.path or "")).resolve()
            if root not in target.parents or not target.is_file():
                raise TranscodeBadRequest("media file not found in the library")
            return file_source(str(target)), target.name
        if req.kind == "url":
            raw = (req.url or "").strip()
            if raw.startswith("/") and not raw.startswith("//"):
                return url_source(self_base + raw, vod=req.vod), raw.split("?")[0][-60:]
            parsed = urlparse(raw)
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or not host:
                raise TranscodeBadRequest("source URL must be http(s)")
            if host not in settings.transcode_allowed_hosts_list:
                raise TranscodeBadRequest(
                    "source host is not allowed; add it to TRANSCODE_ALLOWED_HOSTS",
                    details={"host": host},
                )
            return url_source(raw, vod=req.vod), f"{host}{parsed.path[-40:]}"
        raise TranscodeBadRequest(f"unknown source kind {req.kind}")

    # ── lifecycle ───────────────────────────────────────────────────────
    def active_count(self) -> int:
        return sum(1 for s in self.sessions.values() if s.active)

    async def create(
        self,
        source: SourceRequest,
        *,
        ladder: str = "720p",
        encoder: EncoderChoice = "auto",
        codec: str = "h264",
        self_base: str,
    ) -> Session:
        settings = get_settings()
        if ladder not in LADDERS:
            raise TranscodeBadRequest(f"ladder must be one of {sorted(LADDERS)}")
        if codec not in ("h264", "hevc", "av1"):
            raise TranscodeBadRequest("codec must be h264, hevc or av1")
        if not await self.ensure_space(2 * self.min_free_bytes()):
            raise TranscodeCapacity(
                "not enough disk space for a new transcode",
                details={"free_mb": self.free_bytes() // 2**20},
            )
        if self.active_count() >= settings.transcode_max_sessions:
            raise TranscodeCapacity(
                f"{settings.transcode_max_sessions} transcodes are already running",
                details={"max_sessions": settings.transcode_max_sessions},
            )
        st = await self.choose_encoder(encoder, codec)
        src, label = self.resolve_source(source, self_base)
        sid = uuid.uuid4().hex[:12]
        out_dir = self.work_dir / sid
        plan = Plan(
            encoder=ENCODERS_BY_NAME[st.name],
            ladder=LADDERS[ladder],
            source=src,
            out_dir=out_dir,
            cuda_filters=st.cuda_filters,
        )
        session = Session(
            id=sid,
            label=label,
            encoder=st,
            ladder=ladder,
            codec=st.codec,
            plan=plan,
            out_dir=out_dir,
            vod=source.vod and source.kind == "url",
        )
        self.sessions[sid] = session
        self.started_total[st.name] = self.started_total.get(st.name, 0) + 1
        await self._launch(session)
        await self._wait_ready(session)
        log.info(
            "transcode_started",
            session=sid,
            encoder=st.name,
            ladder=ladder,
            pipeline=pipeline_name(session),
            status=session.status,
        )
        return session

    async def _launch(self, s: Session) -> None:
        caps = await self.capabilities()
        assert caps.ffmpeg
        shutil.rmtree(s.out_dir, ignore_errors=True)
        s.out_dir.mkdir(parents=True)
        for r in s.plan.ladder:
            (s.out_dir / r.name).mkdir()
        plan = s.plan if s.hw_decode else replace(s.plan, hw_decode=False)
        cmd = build_command(caps.ffmpeg, plan)
        s.attempts += 1
        s.status = "starting"
        s.progress = Progress()
        s.started_mono = time.monotonic()
        s.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
        try:
            s.ps = psutil.Process(s.proc.pid)
            s.ps.cpu_percent(None)
        except psutil.Error:
            s.ps = None
        s.tasks = [
            asyncio.create_task(self._read_progress(s)),
            asyncio.create_task(self._read_stderr(s)),
            asyncio.create_task(self._watch_exit(s)),
        ]

    async def _read_progress(self, s: Session) -> None:
        assert s.proc and s.proc.stdout
        parser = ProgressParser()
        async for raw in s.proc.stdout:
            snap = parser.feed(raw.decode(errors="replace"))
            if snap:
                s.progress = snap
                if s.status == "starting" and snap.frame > 0 and self._playlist_ready(s):
                    s.status = "running"

    async def _read_stderr(self, s: Session) -> None:
        assert s.proc and s.proc.stderr
        async for raw in s.proc.stderr:
            line = raw.decode(errors="replace").strip()
            if line:
                s.stderr_tail.append(line)

    async def _watch_exit(self, s: Session) -> None:
        assert s.proc
        proc = s.proc
        code = await proc.wait()
        if proc is not s.proc:  # superseded by a retry
            return
        lived = time.monotonic() - s.started_mono
        if s.status in ("ended", "failed"):  # stopped on purpose
            return
        gpu_decode = (
            s.encoder.family == "nvenc"
            and s.plan.cuda_filters
            and s.hw_decode
            and s.plan.source.decodable_on_gpu
        )
        if code != 0 and gpu_decode and lived < EARLY_EXIT_S:
            log.warning(
                "transcode_gpu_decode_fallback",
                session=s.id,
                error=" | ".join(list(s.stderr_tail)[-3:]),
            )
            s.hw_decode = False
            await self._launch(s)
            return
        s.ended_mono = time.monotonic()
        if code == 0 or s.progress.ended:
            s.status = "ended"
        else:
            s.status = "failed"
            s.error = " | ".join(list(s.stderr_tail)[-3:]) or f"ffmpeg exited with {code}"
            self.failed_total[s.encoder.name] = self.failed_total.get(s.encoder.name, 0) + 1
            log.warning(
                "transcode_failed",
                session=s.id,
                encoder=s.encoder.name,
                code=code,
                error=s.error[:300],
            )

    def _playlist_ready(self, s: Session) -> bool:
        if not (s.out_dir / "master.m3u8").exists():
            return False
        first = s.out_dir / s.plan.ladder[0].name / "index.m3u8"
        try:
            return "#EXTINF" in first.read_text(errors="replace")
        except OSError:
            return False

    async def _wait_ready(self, s: Session) -> None:
        deadline = time.monotonic() + READY_TIMEOUT_S
        while time.monotonic() < deadline:
            if s.status == "failed":
                raise TranscodeFailed(
                    "ffmpeg could not transcode this source",
                    details={"session": s.id, "error": s.error},
                )
            if self._playlist_ready(s):
                if s.status == "starting":
                    s.status = "running"
                return
            await asyncio.sleep(0.25)
        # Still starting (a slow upstream): the client polls the session.

    async def stop(self, sid: str) -> Session:
        s = self.get(sid)
        s.stopped = True
        if s.active:
            s.status = "ended"
            s.ended_mono = time.monotonic()
            await self._kill(s)
            log.info("transcode_stopped", session=sid)
        return s

    async def _kill(self, s: Session) -> None:
        proc = s.proc
        if proc and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        for t in s.tasks:
            t.cancel()

    def _cleanup(self, s: Session) -> None:
        shutil.rmtree(s.out_dir, ignore_errors=True)

    # ── disk capacity ───────────────────────────────────────────────────
    # A full disk doesn't make ffmpeg fail: the HLS muxer keeps going and
    # writes 0-byte segments and playlists, which players report as parse
    # errors. So space is managed here, before ffmpeg ever sees ENOSPC.
    def free_bytes(self) -> int:
        try:
            return shutil.disk_usage(self.work_dir).free
        except OSError:
            return 0

    @staticmethod
    def min_free_bytes() -> int:
        return get_settings().transcode_min_free_mb * 2**20

    async def ensure_space(self, need: int) -> bool:
        """Free up to `need` bytes: finished sessions first (oldest first), then
        the longest-idle running ones. Evicted running sessions are marked failed,
        so their players fall back to the direct stream instead of stalling."""
        if self.free_bytes() >= need:
            return True
        for s in sorted((s for s in self.sessions.values() if not s.active),
                        key=lambda s: s.ended_mono or 0.0):
            self._cleanup(s)
            self.sessions.pop(s.id, None)
            log.warning("transcode_evicted", session=s.id, reason="disk", state="ended")
            if self.free_bytes() >= need:
                return True
        for s in sorted((s for s in self.sessions.values() if s.active), key=lambda s: s.last_access):
            await self._fail(s, "stopped to free disk space")
            self._cleanup(s)
            log.warning("transcode_evicted", session=s.id, reason="disk", state="running")
            if self.free_bytes() >= need:
                return True
        return self.free_bytes() >= need

    async def _fail(self, s: Session, error: str) -> None:
        await self.stop(s.id)
        s.status = "failed"
        s.error = error
        self.failed_total[s.encoder.name] = self.failed_total.get(s.encoder.name, 0) + 1

    def _output_empty(self, s: Session) -> bool:
        """A playlist that exists but is empty while segments exist: output is
        no longer being written (with hls_flags temp_file this never happens
        in normal operation)."""
        rendition = s.out_dir / s.plan.ladder[0].name
        try:
            return (rendition / "index.m3u8").stat().st_size == 0 and any(rendition.glob("seg_*"))
        except OSError:
            return False

    def get(self, sid: str) -> Session:
        s = self.sessions.get(sid)
        if not s:
            raise TranscodeNotFound("no such transcode session")
        return s

    def touch(self, sid: str) -> Session:
        s = self.get(sid)
        s.last_access = time.monotonic()
        return s

    def file_path(self, sid: str, rel: str) -> Path:
        s = self.touch(sid)
        target = (s.out_dir / rel).resolve()
        if s.out_dir.resolve() not in target.parents:
            raise TranscodeNotFound("no such file")
        return target

    # ── reaping and stats ───────────────────────────────────────────────
    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.reap()
            except Exception as exc:
                log.warning("transcode_reaper_error", error=str(exc))

    async def reap(self) -> None:
        idle = get_settings().transcode_idle_timeout_s
        now = time.monotonic()
        if self.free_bytes() < self.min_free_bytes():
            log.warning("transcode_disk_low", free_mb=self.free_bytes() // 2**20)
            await self.ensure_space(self.min_free_bytes())
        for s in list(self.sessions.values()):
            if s.active:
                s.empty_ticks = s.empty_ticks + 1 if self._output_empty(s) else 0
                if s.empty_ticks >= 2:
                    log.warning("transcode_output_empty", session=s.id)
                    await self._fail(s, "output stopped being written (disk full?)")
                    continue
            limit = VOD_IDLE_S if s.vod else idle
            if s.active and now - s.last_access > limit:
                log.info("transcode_idle_stop", session=s.id, idle_s=round(now - s.last_access))
                await self.stop(s.id)
            # A VOD that finished encoding is still being watched: keep its
            # files until the viewer leaves (DELETE) or goes idle.
            keep = s.vod and not s.stopped and now - s.last_access <= limit
            if not s.active and s.ended_mono and now - s.ended_mono > KEEP_ENDED_S and not keep:
                self._cleanup(s)
                self.sessions.pop(s.id, None)

    def sample_cpu(self) -> None:
        for s in self.sessions.values():
            if s.active and s.ps is not None:
                try:
                    if s.proc and s.ps.pid != s.proc.pid:
                        s.ps = psutil.Process(s.proc.pid)
                        s.ps.cpu_percent(None)
                    s.cpu_percent = s.ps.cpu_percent(None)
                except psutil.Error:
                    s.cpu_percent = 0.0
            elif not s.active:
                s.cpu_percent = 0.0


_manager: TranscodeManager | None = None


def get_manager() -> TranscodeManager:
    global _manager
    if _manager is None:
        _manager = TranscodeManager()
    return _manager


def reset_manager_for_tests() -> None:
    global _manager
    _manager = None


def host_stats() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    return {
        "cpu_percent": psutil.cpu_percent(None),
        "cpu_count": os.cpu_count() or 1,
        "memory_used_mib": round((vm.total - vm.available) / 2**20),
        "memory_total_mib": round(vm.total / 2**20),
    }
