"""Remote GPU worker: borrow another machine's GPU over the LAN.

Topology: the controller (for example a Mac mini that runs TeleFlix for the
household) has no NVIDIA GPU; a worker (for example a Windows PC with an RTX
card, running the TeleFlix backend in Docker) does. The controller keeps
serving the app; GPU sessions are created on the worker through its normal
`/transcode` API and the HLS output is relayed back through the controller,
so players only ever talk to one origin.

Worker side needs nothing special: it is a stock backend with
`TRANSCODE_WORKER_TOKEN` set (see `require_worker_token`). Controller side:
`TRANSCODE_REMOTE_WORKER=http://<worker>:8001` and the same token.

Remote session ids are prefixed with `w-` so the router can tell them apart.
"""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import Request

from app.config import get_settings
from app.logging_config import get_logger
from app.transcode.manager import (
    TranscodeBadRequest,
    TranscodeFailed,
    TranscodeNotFound,
    TranscodeUnavailable,
)

log = get_logger(__name__)

PREFIX = "w-"
TOKEN_HEADER = "X-Teleflix-Worker-Token"


def require_worker_token(request: Request) -> None:
    """On a worker, every /transcode call must carry the shared token.

    The bundled nginx injects it for the worker's own web UI, so only direct
    hits on the published backend port (the controller) need to send it.
    """
    token = get_settings().transcode_worker_token
    if not token:
        return
    sent = request.headers.get(TOKEN_HEADER, "")
    if not hmac.compare_digest(sent, token):
        raise TranscodeUnavailable(
            "worker token missing or wrong", details={"header": TOKEN_HEADER}
        )


class RemoteWorker:
    def __init__(self, base: str, token: str, name: str) -> None:
        self.base = base.rstrip("/")
        self.name = name
        self.client = httpx.AsyncClient(
            base_url=self.base,
            headers={TOKEN_HEADER: token} if token else {},
            timeout=httpx.Timeout(20.0, connect=4.0),
        )

    async def close(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = await self.client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise TranscodeUnavailable(f"GPU worker {self.name} is unreachable: {exc}") from exc
        if resp.status_code == 404:
            raise TranscodeNotFound("no such session on the GPU worker")
        if resp.status_code == 422:
            raise TranscodeBadRequest(_message(resp), details={"worker": self.name})
        if resp.status_code >= 400:
            raise TranscodeFailed(
                _message(resp), details={"worker": self.name, "status": resp.status_code}
            )
        return resp.json() if resp.content else None

    async def capabilities(self) -> dict[str, Any]:
        return await self._call("GET", "/transcode/capabilities")

    async def stats(self) -> dict[str, Any]:
        return await self._call("GET", "/transcode/stats")

    async def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._wrap(await self._call("POST", "/transcode/sessions", json=payload))

    async def get(self, sid: str) -> dict[str, Any]:
        return self._wrap(await self._call("GET", f"/transcode/sessions/{_strip(sid)}"))

    async def stop(self, sid: str) -> dict[str, Any]:
        return self._wrap(await self._call("DELETE", f"/transcode/sessions/{_strip(sid)}"))

    async def open_file(self, sid: str, path: str) -> httpx.Response:
        req = self.client.build_request("GET", f"/transcode/sessions/{_strip(sid)}/files/{path}")
        try:
            resp = await self.client.send(req, stream=True)
        except httpx.HTTPError as exc:
            raise TranscodeUnavailable(f"GPU worker {self.name} is unreachable: {exc}") from exc
        if resp.status_code >= 400:
            await resp.aclose()
            raise TranscodeNotFound("not written yet")
        return resp

    def wrap_session(self, s: dict[str, Any]) -> dict[str, Any]:
        return self._wrap(s)

    def _wrap(self, s: dict[str, Any]) -> dict[str, Any]:
        sid = PREFIX + s["id"]
        return {
            **s,
            "id": sid,
            "node": self.name,
            "playlist": f"/transcode/sessions/{sid}/files/master.m3u8",
        }


async def iter_body(resp: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for chunk in resp.aiter_raw():
            yield chunk
    finally:
        await resp.aclose()


def _strip(sid: str) -> str:
    return sid[len(PREFIX) :] if sid.startswith(PREFIX) else sid


def _message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        return body.get("error", {}).get("message") or str(body)[:200]
    except ValueError:
        return resp.text[:200] or f"worker returned {resp.status_code}"


def is_remote(sid: str) -> bool:
    return sid.startswith(PREFIX)


_worker: RemoteWorker | None = None


def get_worker() -> RemoteWorker | None:
    global _worker
    s = get_settings()
    if not s.transcode_remote_worker:
        return None
    if _worker is None:
        _worker = RemoteWorker(
            s.transcode_remote_worker, s.transcode_remote_token, s.transcode_remote_name
        )
    return _worker


async def close_worker() -> None:
    global _worker
    if _worker is not None:
        await _worker.close()
        _worker = None
