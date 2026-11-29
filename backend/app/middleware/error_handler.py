"""Global exception handlers — every error path emits the same `ErrorEnvelope` shape."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.errors import ScraperError
from app.logging_config import get_logger
from app.middleware.request_id import get_request_id
from app.models.api import ErrorBody, ErrorEnvelope

log = get_logger(__name__)


def _envelope(
    *,
    code: str,
    message: str,
    request_id: str,
    details: dict[str, Any] | None = None,
    status_code: int,
) -> JSONResponse:
    body = ErrorEnvelope(
        error=ErrorBody(
            code=code,
            message=message,
            details=details,
            request_id=request_id,
        )
    )
    # When an error carries `retry_after_s` (e.g. IPTVSlotBusyUpstream
    # with circuit_open during a cooldown window), surface it as the
    # standard HTTP `Retry-After` header too. This lets HTTP clients
    # that don't parse our JSON envelope still respect the cooldown
    # — specifically, the native ExoPlayer in IptvPlayerActivity reads
    # `Retry-After` from `HttpDataSource$InvalidResponseCodeException.
    # headerFields` and the LoadErrorHandlingPolicy uses it to wait
    # out the cooldown instead of fast-failing into onPlayerError.
    headers: dict[str, str] = {}
    if details:
        retry_after = details.get("retry_after_s")
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            # Standards: Retry-After is integer seconds (or HTTP-date).
            # Cap at 120s as sanity — anything longer is a real outage
            # the user should see in the Reconnecting UI.
            headers["Retry-After"] = str(min(120, max(1, int(round(retry_after)))))
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        headers=headers or None,
    )


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ScraperError)
    async def _handle_scraper_error(request: Request, exc: ScraperError) -> JSONResponse:
        request_id = get_request_id(request)
        log_fn = log.warning if exc.status_code < 500 else log.error
        log_fn(
            "scraper_error",
            code=exc.code,
            status=exc.status_code,
            message=exc.message,
            details=exc.details,
        )
        return _envelope(
            code=exc.code,
            message=exc.message,
            details=exc.details or None,
            status_code=exc.status_code,
            request_id=request_id,
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = get_request_id(request)
        errors = exc.errors()
        log.warning("request_validation_failed", errors=errors)
        return _envelope(
            code="VALIDATION_ERROR",
            message="Request body failed validation.",
            details={"errors": _sanitize_validation_errors(errors)},
            status_code=422,
            request_id=request_id,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        request_id = get_request_id(request)
        # 404 / 405 / 401 / 403 / etc. routed through the same envelope.
        code_map = {
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            401: "UNAUTHENTICATED",
            403: "FORBIDDEN",
            413: "PAYLOAD_TOO_LARGE",
            415: "UNSUPPORTED_MEDIA_TYPE",
            429: "RATE_LIMITED",
        }
        code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        return _envelope(
            code=code,
            message=str(exc.detail) if exc.detail else "HTTP error",
            status_code=exc.status_code,
            request_id=request_id,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        request_id = get_request_id(request)
        log.exception("unhandled_exception", error=str(exc))
        return _envelope(
            code="INTERNAL_ERROR",
            message="An unexpected error occurred.",
            status_code=500,
            request_id=request_id,
        )


def _sanitize_validation_errors(
    errors: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Strip Pydantic's `ctx` (which can include non-JSON-serializable values like exceptions)."""
    sanitized: list[dict[str, Any]] = []
    for err in errors:
        clean = {k: v for k, v in err.items() if k != "ctx"}
        sanitized.append(clean)
    return sanitized
