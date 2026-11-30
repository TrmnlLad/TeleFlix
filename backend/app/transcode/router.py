"""GPU Lab HTTP API: capabilities, live stats, sessions, HLS output, benchmark.

Sessions run on this machine ("local") or on a remote GPU worker (ids start
with `w-`); every endpoint dispatches on that, so callers never need to know
where the GPU physically is.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import APIRouter, Depends, Request, status
from fastapi import Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.logging_config import get_logger
from app.transcode.ffmpeg_cmd import ENCODERS_BY_NAME
from app.transcode.manager import (
    SourceRequest,
    TranscodeBadRequest,
    TranscodeNotFound,
    TranscodeUnavailable,
    get_manager,
)
from app.transcode.remote import (
    RemoteWorker,
    get_worker,
    is_remote,
    iter_body,
    require_worker_token,
)
from app.transcode.telemetry import gpu_samples, snapshot

log = get_logger(__name__)
router = APIRouter(
    prefix="/transcode", tags=["transcode"], dependencies=[Depends(require_worker_token)]
)

_MEDIA_TYPES = {
    ".m3u8": "application/vnd.apple.mpegurl",
    ".ts": "video/mp2t",
    ".m4s": "video/iso.segment",
    ".mp4": "video/mp4",
}


class SourceIn(BaseModel):
    kind: Literal["demo", "media", "url"] = "demo"
    url: str | None = Field(
        default=None,
        max_length=2000,
        description="url: absolute (allowed hosts) or a path on this backend",
    )
    path: str | None = Field(
        default=None, max_length=500, description="media: path inside TRANSCODE_MEDIA_DIR"
    )
    fps: int = Field(default=60, description="demo: frame rate")
    height: int = Field(default=1080, description="demo: frame height")
    vod: bool = Field(
        default=False,
        description="url: a movie/episode. Encoded ahead of real time into a seekable "
        "event playlist; the session survives pauses.",
    )


class SessionCreate(BaseModel):
    source: SourceIn = Field(default_factory=SourceIn)
    ladder: Literal["1080p", "720p", "480p", "abr"] = "720p"
    encoder: str = Field(
        default="auto", max_length=40, description="auto | gpu | cpu | an ffmpeg encoder name"
    )
    codec: Literal["h264", "hevc", "av1"] = "h264"
    node: Literal["auto", "local", "remote"] = Field(
        default="auto",
        description="Where to run it. auto = the remote GPU worker when the request wants "
        "NVENC and this machine has none.",
    )


class SessionOut(BaseModel):
    id: str
    node: str = "local"
    label: str
    status: str
    error: str | None
    encoder: str
    family: str
    gpu: bool
    codec: str
    ladder: str
    renditions: list[str]
    pipeline: str
    playlist: str
    created_at: float
    uptime_s: float
    fps: float
    speed: float
    frames: int
    dropped_frames: int
    bitrate_kbps: float
    cpu_percent: float
    attempts: int
    vod: bool = False
    out_time_s: float = 0.0


async def best_variant(self_base: str, path: str) -> str:
    """For a master playlist on this backend, the path of its highest-bandwidth
    variant. ffmpeg's `[0:v]` would otherwise take the first (usually lowest)
    one. Anything unexpected returns `path` unchanged."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(self_base + path)
        text = r.text if r.status_code == 200 else ""
    except httpx.HTTPError:
        return path
    return pick_best_variant(text, self_base + path) or path


def pick_best_variant(playlist: str, playlist_url: str) -> str | None:
    """Pure part of best_variant: returns a path (+query) on the same origin."""
    best: tuple[int, str] | None = None
    lines = [ln.strip() for ln in playlist.splitlines()]
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        m = re.search(r"[:,]BANDWIDTH=(\d+)", line)
        uri = next((u for u in lines[i + 1 :] if u and not u.startswith("#")), None)
        if m and uri and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), uri)
    if best is None:
        return None
    absolute = urlsplit(urljoin(playlist_url, best[1]))
    if absolute.netloc != urlsplit(playlist_url).netloc:
        return None
    return absolute.path + (f"?{absolute.query}" if absolute.query else "")


def _self_base(request: Request) -> str:
    """How ffmpeg (a child of this process) reaches this backend: loopback on
    the port the server is actually bound to, whatever proxy sits in front."""
    server = request.scope.get("server") or ("127.0.0.1", 8000)
    return f"http://127.0.0.1:{server[1]}"


async def _remote_or_none() -> dict[str, Any] | None:
    worker = get_worker()
    if not worker:
        return None
    try:
        caps = await worker.capabilities()
        return {"name": worker.name, "url": worker.base, "reachable": True, "capabilities": caps}
    except Exception as exc:
        return {"name": worker.name, "url": worker.base, "reachable": False, "error": str(exc)}


@router.get("/capabilities", operation_id="transcode_capabilities")
async def capabilities(refresh: bool = False) -> dict[str, Any]:
    caps = await get_manager().capabilities(refresh=refresh)
    gpus = await asyncio.to_thread(gpu_samples)
    s = get_settings()
    return {
        **caps.to_dict(),
        "gpus": [g.to_dict() for g in gpus],
        "max_sessions": s.transcode_max_sessions,
        "media_library": bool(s.transcode_media_dir),
        "default_encoder": s.transcode_encoder,
        "remote": await _remote_or_none(),
    }


@router.get("/stats", operation_id="transcode_stats")
async def stats() -> dict[str, Any]:
    local = await asyncio.to_thread(snapshot)
    worker = get_worker()
    nodes: list[dict[str, Any]] = [{"name": "local", "reachable": True, **local}]
    if worker:
        try:
            remote = await worker.stats()
            remote["sessions"] = [worker.wrap_session(x) for x in remote.get("sessions", [])]
            nodes.append({"name": worker.name, "reachable": True, **remote})
        except Exception as exc:
            nodes.append({"name": worker.name, "reachable": False, "error": str(exc)})
    return {**local, "nodes": nodes}


@router.get("/sessions", operation_id="transcode_sessions_list", response_model=list[SessionOut])
async def list_sessions() -> list[dict[str, Any]]:
    mgr = get_manager()
    mgr.sample_cpu()
    out = [s.public() for s in mgr.sessions.values()]
    worker = get_worker()
    if worker:
        try:
            remote = await worker.stats()
            out += [worker.wrap_session(x) for x in remote.get("sessions", [])]
        except Exception:
            pass
    return out


async def _wants_remote(payload: SessionCreate) -> bool:
    worker = get_worker()
    if payload.node == "local" or worker is None:
        if payload.node == "remote":
            raise TranscodeBadRequest(
                "no remote GPU worker is configured (TRANSCODE_REMOTE_WORKER)"
            )
        return False
    if payload.node == "remote":
        return True
    # auto: only reach out when the request needs NVENC and this box lacks it.
    spec = ENCODERS_BY_NAME.get(payload.encoder)
    wants_nvenc = payload.encoder in ("gpu", "auto") or (
        spec is not None and spec.family == "nvenc"
    )
    if not wants_nvenc:
        return False
    caps = await get_manager().capabilities()
    return caps.best("nvenc", payload.codec) is None


@router.post(
    "/sessions",
    operation_id="transcode_sessions_create",
    response_model=SessionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_session(payload: SessionCreate, request: Request) -> dict[str, Any]:
    src = payload.source
    if src.kind == "url" and src.vod and (src.url or "").startswith("/"):
        src.url = await best_variant(_self_base(request), src.url or "")
    if await _wants_remote(payload):
        worker = get_worker()
        assert worker
        body = payload.model_dump()
        body["node"] = "local"  # the worker runs it itself
        if src.kind == "url" and (src.url or "").startswith("/"):
            base = get_settings().transcode_public_base
            if not base:
                raise TranscodeBadRequest(
                    "set TRANSCODE_PUBLIC_BASE so the GPU worker can reach this server's streams"
                )
            body["source"]["url"] = base.rstrip("/") + (src.url or "")
        try:
            return await worker.create(body)
        except TranscodeUnavailable:
            if payload.node == "remote" or ENCODERS_BY_NAME.get(payload.encoder):
                raise
            log.warning("transcode_remote_unreachable_fallback_local", worker=worker.name)
    session = await get_manager().create(
        SourceRequest(
            kind=src.kind, url=src.url, path=src.path, fps=src.fps, height=src.height, vod=src.vod
        ),
        ladder=payload.ladder,
        encoder=payload.encoder,
        codec=payload.codec,
        self_base=_self_base(request),
    )
    return session.public()


def _worker_for(session_id: str) -> RemoteWorker:
    worker = get_worker()
    if not worker:
        raise TranscodeNotFound("no such transcode session")
    return worker


@router.get(
    "/sessions/{session_id}", operation_id="transcode_sessions_get", response_model=SessionOut
)
async def get_session(session_id: str) -> dict[str, Any]:
    if is_remote(session_id):
        return await _worker_for(session_id).get(session_id)
    mgr = get_manager()
    mgr.sample_cpu()
    return mgr.touch(session_id).public()


@router.delete(
    "/sessions/{session_id}", operation_id="transcode_sessions_stop", response_model=SessionOut
)
async def stop_session(session_id: str) -> dict[str, Any]:
    if is_remote(session_id):
        return await _worker_for(session_id).stop(session_id)
    return (await get_manager().stop(session_id)).public()


@router.get("/sessions/{session_id}/files/{path:path}", include_in_schema=False)
async def session_file(session_id: str, path: str) -> Response:
    suffix = Path(path).suffix
    headers = {"Cache-Control": "no-cache" if suffix == ".m3u8" else "max-age=60"}
    media_type = _MEDIA_TYPES.get(suffix, "application/octet-stream")
    if is_remote(session_id):
        resp = await _worker_for(session_id).open_file(session_id, path)
        return StreamingResponse(iter_body(resp), media_type=media_type, headers=headers)
    target = get_manager().file_path(session_id, path)
    if not target.is_file():
        raise TranscodeNotFound("not written yet")
    return FileResponse(target, media_type=media_type, headers=headers)


def report_dir() -> Path:
    from app.transcode.bench import default_report_dir

    return default_report_dir()


@router.get("/benchmarks/latest", operation_id="transcode_benchmark_latest")
async def latest_benchmark() -> dict[str, Any]:
    """This machine's latest report, else the GPU worker's."""
    path = report_dir() / "latest.json"
    if path.is_file():
        return {**json.loads(path.read_text()), "node": "local"}
    worker = get_worker()
    if worker:
        try:
            data = await worker._call("GET", "/transcode/benchmarks/latest")
            return {**data, "node": worker.name}
        except Exception:
            pass
    raise TranscodeNotFound("no benchmark has been run yet")
