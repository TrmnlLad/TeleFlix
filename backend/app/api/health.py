"""Health, readiness, and version endpoints."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Response

from app import __version__
from app.cache.factory import get_cache
from app.config import get_settings
from app.http.client import get_vidfast_client, get_vidfast_semaphore, request_with_timeout
from app.logging_config import get_logger
from app.models.api import HealthResponse, ReadinessCheck, ReadinessResponse, VersionResponse

router = APIRouter(tags=["health"])
log = get_logger(__name__)

READINESS_TIMEOUT_S = 3.0


@router.get(
    "/healthz",
    operation_id="liveness",
    response_model=HealthResponse,
    summary="Liveness probe",
    description="Always returns 200 if the process is up. No external deps.",
)
async def healthz() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get(
    "/readyz",
    operation_id="readiness",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    description="Checks cache (Redis or memory) and VidFast reachability.",
)
async def readyz(response: Response) -> ReadinessResponse:
    cache_check, vidfast_check = await asyncio.gather(
        _check_cache(),
        _check_vidfast(),
        return_exceptions=False,
    )
    checks = {"cache": cache_check, "vidfast": vidfast_check}
    all_ok = all(c.ok for c in checks.values())
    if not all_ok:
        response.status_code = 503
    return ReadinessResponse(
        status="ready" if all_ok else "not_ready",
        checks=checks,
    )


@router.get(
    "/version",
    operation_id="get_version",
    response_model=VersionResponse,
    summary="Build metadata",
)
async def version() -> VersionResponse:
    settings = get_settings()
    return VersionResponse(
        version=__version__,
        git_sha=settings.build_sha,
        environment=settings.environment,
    )


async def _check_cache() -> ReadinessCheck:
    try:
        ok = await asyncio.wait_for(get_cache().ping(), timeout=READINESS_TIMEOUT_S)
        return ReadinessCheck(ok=bool(ok), detail=None if ok else "ping returned falsy")
    except (TimeoutError, Exception) as e:
        log.warning("readiness_cache_failed", error=str(e))
        return ReadinessCheck(ok=False, detail=str(e))


async def _check_vidfast() -> ReadinessCheck:
    try:
        client = get_vidfast_client()
        sem = get_vidfast_semaphore()
        resp = await asyncio.wait_for(
            request_with_timeout(client, "HEAD", "/", semaphore=sem),
            timeout=READINESS_TIMEOUT_S,
        )
        ok = resp.status_code < 500
        return ReadinessCheck(ok=ok, detail=None if ok else f"status={resp.status_code}")
    except (TimeoutError, Exception) as e:
        log.warning("readiness_vidfast_failed", error=str(e))
        return ReadinessCheck(ok=False, detail=str(e))
