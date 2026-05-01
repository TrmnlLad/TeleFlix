"""HLS proxy endpoint.

The frontend's hls.js can't fetch directly from VidFast's CDN: their Cloudflare WAF
returns 403 for any browser-originated request unless the magic header
`Referer: https://vidfast.pro/` is set. Browsers can't lie about Referer, so we
proxy server-side.

Each extracted stream is registered with a UUID-shaped `stream_id`. The proxy URL
shape is `/stream/{stream_id}/{path}`. The cache stores
`stream_id → {host, prefix, token}`, which lets us reconstruct the upstream URL:

    https://{host}/{prefix}/{token}/{path}

VidFast's two URL schemes (/cdn{N}/{token}/... and /afc7d47f/{long-token}/...) both
fit this template; the prefix segment is whatever VidFast used for that server.

For .m3u8 responses we rewrite the body so segment URLs also flow through us
(otherwise the player would hit `*.workers.dev` directly and get 403'd again).
"""

from __future__ import annotations

import re
from typing import Any

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import StreamUnavailable
from app.logging_config import get_logger

router = APIRouter(tags=["stream"], include_in_schema=False)
log = get_logger(__name__)

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "origin",
    "referer",
    "cookie",
}


def _stream_cache_key(stream_id: str) -> str:
    return f"proxy:stream:{stream_id}"


async def remember_stream(
    *,
    stream_id: str,
    host: str,
    prefix: str,
    token: str,
) -> None:
    """Persist `stream_id → upstream` so the proxy can route subsequent requests."""
    settings = get_settings()
    await get_cache().set(
        _stream_cache_key(stream_id),
        {"host": host, "prefix": prefix, "token": token},
        ttl=settings.cache_ttl_m3u8_s * 4,
    )


async def _lookup_stream(stream_id: str) -> tuple[str, str, str]:
    """Returns (host, prefix, token) for the given stream id."""
    cached = await get_cache().get(_stream_cache_key(stream_id))
    if not cached or not all(k in cached for k in ("host", "prefix", "token")):
        raise StreamUnavailable(
            "Stream id not recognized or expired. Re-resolve the title.",
            details={"stream_id": stream_id[:12] + "…"},
        )
    return str(cached["host"]), str(cached["prefix"]), str(cached["token"])


@router.get("/stream/{stream_id}/{path:path}")
async def stream_proxy(stream_id: str, path: str, request: Request) -> Response:
    settings = get_settings()
    host, prefix, token = await _lookup_stream(stream_id)
    upstream_url = f"https://{host}/{prefix}/{token}/{path}"

    fwd_headers: dict[str, str] = {
        "Referer": "https://vidfast.pro/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Accept-Encoding": "identity",  # raw bytes for body rewrite
    }
    if (rng := request.headers.get("range")):
        fwd_headers["Range"] = rng

    is_playlist = path.endswith(".m3u8")
    timeout = httpx.Timeout(settings.http_timeout_s, read=60.0)

    if is_playlist:
        # m3u8 bodies are tiny (≤ ~150KB). Buffer + rewrite.
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            upstream = await client.get(upstream_url, headers=fwd_headers)
            if upstream.status_code >= 400:
                log.warning(
                    "stream_proxy_upstream_error",
                    status=upstream.status_code,
                    url=upstream_url,
                )
                return Response(status_code=upstream.status_code, content=b"")

            body = upstream.text
            # Rewrite ALL `/{prefix}/{token}/...` references to `/stream/{stream_id}/...`
            # so segment URLs in the playlist stay on our proxy. Both schemes covered.
            rewritten = re.sub(
                rf"/{re.escape(prefix)}/{re.escape(token)}/",
                f"/stream/{stream_id}/",
                body,
            )
            return Response(
                content=rewritten,
                status_code=upstream.status_code,
                media_type=upstream.headers.get(
                    "content-type", "application/vnd.apple.mpegurl"
                ),
                headers={"Cache-Control": "private, max-age=300"},
            )

    # Segment streaming path — don't buffer.
    client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    req = client.build_request("GET", upstream_url, headers=fwd_headers)
    upstream = await client.send(req, stream=True)

    if upstream.status_code >= 400:
        await upstream.aclose()
        await client.aclose()
        log.warning(
            "stream_proxy_segment_error",
            status=upstream.status_code,
            url=upstream_url,
        )
        return Response(status_code=upstream.status_code, content=b"")

    safe_headers: dict[str, str] = {}
    for k, v in upstream.headers.items():
        if k.lower() not in HOP_BY_HOP and k.lower() != "content-length":
            safe_headers[k] = v
    if (cl := upstream.headers.get("content-length")):
        safe_headers["Content-Length"] = cl

    async def stream() -> Any:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        stream(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/octet-stream"),
        headers=safe_headers,
    )
