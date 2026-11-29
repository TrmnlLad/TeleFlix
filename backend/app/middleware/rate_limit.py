"""Per-resource rate limit middleware for the IPTV proxy.

Buckets are tiered by the resource each one protects, NOT by some
arbitrary "is this localhost" heuristic. Each bucket's identity tuple
matches the granularity at which that resource scales — defense lines
up with the cost ceiling of each endpoint:

  /iptv/stream/live/{id}.m3u8                 — ACQUIRE, per-IP
      Creates a session, costs a slot in the pool. Per-IP defense
      against rapid session enumeration / slot exhaustion attacks.
      Tight burst, low refill.

  /iptv/stream/segment/{sid}/...              — SESSION-BOUND, per-(IP, sid)
  /iptv/stream/hls/{sid}.m3u8                 — SESSION-BOUND, per-(IP, sid)
  /iptv/stream/refresh/{sid}                  — SESSION-BOUND, per-(IP, sid)
  /iptv/stream/release/{sid}                  — SESSION-BOUND, per-(IP, sid)
      The session itself is already gated by the slot pool — once
      acquired, the cost ceiling is bounded by upstream provider's
      slot. So the rate limit here protects against in-session abuse
      (a buggy hls.js spinning on the segment endpoint) rather than
      against creating new sessions. Per-session keying means two
      simultaneously-playing TVs from the same source IP each get
      their own bucket, which matters when the IP is shared (NAT,
      household behind one router, reverse proxy in front of the app).

  /iptv/image-proxy                           — IMAGE, per-IP
      One <img> per channel-rail row, server-cached 7d. Bucket is
      sized for cold-cache mounts.

  /iptv/* (everything else)                   — METADATA, per-IP
      Categories, live, EPG, etc. ~250 calls per page mount in the
      worst case (one EPG-now per visible channel).

State is in-process. Idle keys pruned every 60s. Survives nothing
across restarts — these are anti-abuse limits, not quota accounting.

The middleware honors X-Forwarded-For (first hop) so it works
correctly behind reverse proxies / Capacitor tunnels.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.logging_config import get_logger
from app.middleware.request_id import get_request_id
from app.models.api import ErrorBody, ErrorEnvelope

log = get_logger(__name__)


@dataclass(slots=True)
class _Bucket:
    capacity: float
    refill_per_s: float
    tokens: float
    last_check: float

    def take(self, now: float) -> bool:
        elapsed = max(0.0, now - self.last_check)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_s)
        self.last_check = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


@dataclass(frozen=True, slots=True)
class _BucketSpec:
    name: str
    capacity: float
    refill_per_s: float

    def fresh(self, now: float) -> _Bucket:
        return _Bucket(self.capacity, self.refill_per_s, self.capacity, now)


_IDLE_PRUNE_AFTER_S = 600.0
_PRUNE_INTERVAL_S = 60.0

# Session id format from app/iptv/slot.py: uuid.uuid4().hex → 32 hex chars.
_SESSION_PATH_RE = re.compile(
    r"^/iptv/stream/(?:segment|refresh|release|hls)/([a-f0-9]{32})(?:\.m3u8)?(?:/|$)"
)


def _specs_from_settings() -> tuple[_BucketSpec, _BucketSpec, _BucketSpec, _BucketSpec]:
    """Build (acquire, session, image, metadata) specs from config. Read at
    middleware-creation time AND on each request via cache-friendly path —
    settings is lru_cached so this is a property access in steady state."""
    s = get_settings()
    acquire = _BucketSpec(
        name="acquire",
        capacity=float(s.iptv_rate_limit_acquire_burst),
        refill_per_s=float(s.iptv_rate_limit_acquire_refill_per_s),
    )
    session = _BucketSpec(
        name="session",
        capacity=float(s.iptv_rate_limit_session_burst),
        refill_per_s=float(s.iptv_rate_limit_session_refill_per_s),
    )
    # Image and metadata buckets keep their original sizing — those paths
    # weren't affected by Bigplans4 prefetch and the existing limits worked.
    image = _BucketSpec(name="image", capacity=500.0, refill_per_s=50.0)
    metadata = _BucketSpec(name="metadata", capacity=300.0, refill_per_s=20.0)
    return acquire, session, image, metadata


@dataclass(slots=True)
class _RouteDecision:
    spec: _BucketSpec
    """Bucket spec applied to this path."""
    extra_key: str
    """Per-resource extra key. Empty string → bucket is purely per-IP.
    Non-empty → keyed per-(IP, this_value), e.g. session_id."""


def _route(path: str, specs: tuple[_BucketSpec, ...]) -> _RouteDecision | None:
    """Map a URL path to (spec, extra_key) or None if unmetered."""
    acquire, session, image, metadata = specs
    if path.startswith("/iptv/stream/live/"):
        return _RouteDecision(acquire, "")
    m = _SESSION_PATH_RE.match(path)
    if m is not None:
        return _RouteDecision(session, m.group(1))
    if path.startswith("/iptv/stream/"):
        # Defensive: anything else under /stream/ uses the acquire bucket.
        # Currently nothing matches this, but prevents a regression if a
        # new stream-side endpoint slips through without being categorized.
        return _RouteDecision(acquire, "")
    if path.startswith("/iptv/image-proxy"):
        return _RouteDecision(image, "")
    if path.startswith("/iptv/"):
        return _RouteDecision(metadata, "")
    return None


class _RateLimiter:
    def __init__(self) -> None:
        # Key shape: (ip, bucket_name, extra_key). extra_key is "" for
        # purely per-IP buckets; non-empty (e.g. session_id) for the
        # session bucket.
        self._buckets: dict[tuple[str, str, str], _Bucket] = {}
        self._lock = asyncio.Lock()
        self._last_prune = time.monotonic()

    async def check(
        self, ip: str, spec: _BucketSpec, extra_key: str
    ) -> bool:
        now = time.monotonic()
        async with self._lock:
            if now - self._last_prune > _PRUNE_INTERVAL_S:
                self._prune(now)
                self._last_prune = now
            key = (ip, spec.name, extra_key)
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = spec.fresh(now)
                self._buckets[key] = bucket
            return bucket.take(now)

    def _prune(self, now: float) -> None:
        stale = [
            k for k, b in self._buckets.items()
            if (now - b.last_check) > _IDLE_PRUNE_AFTER_S
        ]
        for k in stale:
            del self._buckets[k]


_limiter = _RateLimiter()


def _client_ip(request: Request) -> str:
    """Best-effort client IP. Behind a tunnel/reverse proxy the source
    socket is the proxy itself, so we trust the first X-Forwarded-For
    hop. For deploys behind a hostile proxy that forges this header the
    operator is responsible for stripping it before the app sees it."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "?"


def _too_many_response(request: Request, spec: _BucketSpec) -> Response:
    request_id = get_request_id(request)
    body = ErrorEnvelope(
        error=ErrorBody(
            code="RATE_LIMITED",
            message=(
                f"Too many requests on this endpoint ({spec.name} bucket). "
                "Slow down — limits exist to keep the IPTV subscription healthy."
            ),
            details={"bucket": spec.name},
            request_id=request_id,
        )
    )
    return JSONResponse(
        status_code=429,
        content=body.model_dump(mode="json"),
        headers={"Retry-After": str(max(1, int(round(1.0 / spec.refill_per_s))))},
    )


def register_rate_limit(app: FastAPI) -> None:
    # Compute specs once at app creation. lru_cached settings make a
    # per-request re-read cheap, but we don't need to — bucket sizes are
    # set from env at startup; they don't change at runtime.
    specs = _specs_from_settings()

    @app.middleware("http")
    async def _rate_limit_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        decision = _route(request.url.path, specs)
        if decision is None:
            return await call_next(request)
        ip = _client_ip(request)
        allowed = await _limiter.check(ip, decision.spec, decision.extra_key)
        if not allowed:
            log.warning(
                "rate_limited",
                ip=ip,
                path=request.url.path,
                bucket=decision.spec.name,
                key_extra=decision.extra_key or None,
            )
            return _too_many_response(request, decision.spec)
        return await call_next(request)


def reset_for_tests() -> None:
    _limiter._buckets.clear()
    _limiter._last_prune = time.monotonic()
