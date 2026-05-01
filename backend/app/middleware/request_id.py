"""Request ID middleware: read incoming X-Request-ID or mint one, bind to structlog context,
echo on the response header. The error handler reads the same contextvar to embed the ID in
error envelopes.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

REQUEST_ID_HEADER = "X-Request-ID"


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER)
        request_id = incoming if incoming and _looks_safe(incoming) else str(uuid.uuid4())

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )
        request.state.request_id = request_id

        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response


def _looks_safe(value: str) -> bool:
    """Reject anything that could be a header-injection vector or an excessively long blob."""
    if len(value) > 128:
        return False
    return all(c.isalnum() or c in "-_." for c in value)


def get_request_id(request: Request) -> str:
    """Helper for handlers — returns the per-request ID set by the middleware."""
    rid = getattr(request.state, "request_id", None)
    return rid if isinstance(rid, str) else "unknown"
