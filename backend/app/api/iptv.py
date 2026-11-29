"""IPTV metadata router — `/iptv/auth`, `/iptv/categories`, `/iptv/live`,
`/iptv/featured`, `/iptv/image-proxy`.

Stream proxy lives in ``app/api/iptv_stream_proxy.py`` (separate concern: long
timeouts, signed-URL tracking, slot lock). EPG router lives under
``app/iptv/epg/api.py``.

See ``iptv technical architecture.md`` §5.4 + §5.5 for cache TTLs and §5.4.4
for image-proxy semantics.
"""

from __future__ import annotations

import base64
import binascii
from typing import Literal
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import IPTVError, IPTVUnavailable
from app.iptv import prober, slot
from app.iptv.client import get_xtream
from app.iptv.models import AuthInfo, Category, LiveChannel
from app.logging_config import get_logger

router = APIRouter(prefix="/iptv", tags=["iptv"])
log = get_logger(__name__)

# Cache TTLs (§5.5).
_TTL_AUTH_S = 5 * 60
_TTL_CATS_S = 60 * 60
_TTL_LIVE_S = 30 * 60
_TTL_FEATURED_S = 30 * 60
_TTL_IMAGE_S = 7 * 24 * 60 * 60

# Image proxy guards (§5.4.4).
_IMAGE_MAX_BYTES = 1 * 1024 * 1024
_IMAGE_TIMEOUT_S = 10.0
_FEATURED_DEFAULT_CAT_IDS = ("151", "152")  # LAT| MEXICO + LAT| ARGENTINA


def _primary_account_cooldown_s() -> float | None:
    """Seconds remaining on a real provider rate-limit cooldown."""
    settings = get_settings()
    if not settings.accounts:
        return None
    account_id = settings.accounts[0].id
    if slot.limit_streak(account_id) == 0:
        return None
    cooling, remaining = slot.is_account_in_cooldown(account_id)
    return remaining if cooling else None


def _raise_metadata_cooling() -> None:
    remaining = _primary_account_cooldown_s()
    if remaining is None:
        return
    raise IPTVUnavailable(
        "IPTV metadata temporarily paused while the provider session counter "
        "decays from a recent stream rate-limit. Cached data still serves; "
        "retry shortly.",
        details={
            "reason": "metadata_paused_for_session_decay",
            "circuit_open": True,
            "retry_after_s": round(remaining + 2.0, 1),
        },
    )


# /iptv/profiles was deleted in Bigplans4 — replaced by GET /profiles
# (DB-backed, supports CRUD). The frontend reads from the new endpoint
# via the typed openapi-fetch client.


# ---------- /iptv/auth ----------


@router.get(
    "/auth",
    operation_id="iptv_auth",
    response_model=AuthInfo,
    summary="Provider auth + subscription state",
    description=(
        "Returns user_info (status, max_connections, active_cons, exp_date, etc.) and "
        "server_info (timezone, server_protocol, etc.). Cached 5 minutes; the slot lock "
        "uses this to detect the user's other devices holding the connection."
    ),
)
async def iptv_auth() -> AuthInfo:
    cache = get_cache()
    cached = await cache.get("iptv:auth")
    if cached is not None:
        return AuthInfo.model_validate(cached)
    _raise_metadata_cooling()
    info = await get_xtream().auth()
    await cache.set("iptv:auth", info.model_dump(mode="json"), ttl=_TTL_AUTH_S)
    return info


# ---------- /iptv/categories ----------


@router.get(
    "/categories",
    operation_id="iptv_categories",
    response_model=list[Category],
    summary="IPTV categories by type",
    description=(
        "Returns the provider's category list for the requested type. Cached 1 hour. "
        "Live = 796 categories on the probed provider; UI must filter/group rather than "
        "ship the whole list flat."
    ),
)
async def iptv_categories(
    type: Literal["live", "vod", "series"] = Query(..., description="Catalogue subset"),
) -> list[Category]:
    cache = get_cache()
    key = f"iptv:cats:{type}"
    cached = await cache.get(key)
    if cached is not None:
        return [Category.model_validate(c) for c in cached]
    _raise_metadata_cooling()
    if type == "live":
        cats = await get_xtream().live_categories()
    else:
        # VOD / series category endpoints land in v2 step 7/9. For v1, reject cleanly.
        raise HTTPException(
            status_code=501, detail=f"categories type={type!r} not yet implemented (v2)"
        )
    await cache.set(key, [c.model_dump(mode="json") for c in cats], ttl=_TTL_CATS_S)
    return cats


# ---------- /iptv/live ----------


@router.get(
    "/live",
    operation_id="iptv_live_streams",
    response_model=list[LiveChannel],
    summary="Live channels in a category",
    description=(
        "Returns the channel list for ``category_id``. Always require a category — the "
        "unscoped call returns 18MB / 7s on the probed provider. Cached 30 minutes."
    ),
)
async def iptv_live(
    category_id: str = Query(..., min_length=1, description="Provider category id"),
) -> list[LiveChannel]:
    cache = get_cache()
    key = f"iptv:live:{category_id}"
    cached = await cache.get(key)
    if cached is not None:
        return [LiveChannel.model_validate(c) for c in cached]
    _raise_metadata_cooling()
    chans = await get_xtream().live_streams(category_id=category_id)
    await cache.set(key, [c.model_dump(mode="json") for c in chans], ttl=_TTL_LIVE_S)
    return chans


# ---------- /iptv/featured ----------


@router.get(
    "/featured",
    operation_id="iptv_featured",
    response_model=list[LiveChannel],
    summary="Curated featured channels for the home page",
    description=(
        "Backend-curated subset for the FeaturedLiveRow on the home page (§6.6.2.B). "
        "v1 default: top channels from cat 151 (LAT| MEXICO) + cat 152 (LAT| ARGENTINA). "
        "Frontend merges with localStorage recents client-side."
    ),
)
async def iptv_featured(
    limit: int = Query(12, ge=1, le=40),
) -> list[LiveChannel]:
    cache = get_cache()
    key = f"iptv:featured:v1:{limit}"
    cached = await cache.get(key)
    if cached is not None:
        return [LiveChannel.model_validate(c) for c in cached]
    _raise_metadata_cooling()
    out: list[LiveChannel] = []
    seen: set[int] = set()
    per_cat = max(1, limit // len(_FEATURED_DEFAULT_CAT_IDS))
    for cat_id in _FEATURED_DEFAULT_CAT_IDS:
        chans = await get_xtream().live_streams(category_id=cat_id)
        for c in chans:
            if c.stream_id in seen:
                continue
            seen.add(c.stream_id)
            out.append(c)
            if len([x for x in out if (x.category_id or "") == cat_id]) >= per_cat:
                break
        if len(out) >= limit:
            break
    out = out[:limit]
    await cache.set(key, [c.model_dump(mode="json") for c in out], ttl=_TTL_FEATURED_S)
    return out


# ---------- /iptv/status ----------


@router.get(
    "/status",
    operation_id="iptv_status",
    summary="Pre-click availability for a batch of channels",
    description=(
        "Returns ``{stream_id: {status: 'live'|'down'|'unknown', checked_at}}``. "
        "Status is derived from a slot-free probe of the upstream auth host:\n\n"
        "* **live**: auth host returned 302 → channel redirects to a CDN.\n"
        "* **down**: auth host returned 200 with a placeholder feed.\n"
        "* **unknown**: probe timed out, was throttled, or hit an unexpected status.\n\n"
        "Concurrency is capped server-side so a single rail mount probing 200 ids "
        "won't 503 the upstream nginx. Per-id results are cached 30 min. Pass up to "
        "500 ids per call (comma-separated)."
    ),
)
async def iptv_status(
    stream_ids: str = Query(..., description="Comma-separated stream ids."),
) -> dict[str, dict[str, object]]:
    ids: list[int] = []
    for tok in stream_ids.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            ids.append(int(tok))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"bad stream_id: {tok!r}") from e
    if not ids:
        return {}
    if len(ids) > 500:
        raise HTTPException(status_code=400, detail="too many stream_ids (max 500)")
    results = await prober.probe_streams(ids)
    return {str(sid): payload for sid, payload in results.items()}


# ---------- /iptv/image-proxy ----------


@router.get(
    "/image-proxy",
    operation_id="iptv_image_proxy",
    summary="Proxy a provider stream_icon URL",
    description=(
        "Provider stream_icon URLs are plain HTTP and would mixed-content-block on an "
        "HTTPS frontend. This endpoint fetches them server-side, gated by a host "
        "allowlist (SSRF defense), 1MB size cap, and 7-day cache. See §5.4.4."
    ),
    responses={200: {"content": {"image/*": {}}}, 403: {}, 502: {}},
)
async def iptv_image_proxy(u: str = Query(..., description="base64url(upstream_url)")) -> Response:
    settings = get_settings()
    try:
        decoded = base64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode("ascii", errors="strict")
    except (binascii.Error, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail="invalid url encoding") from e
    parsed = urlparse(decoded)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(status_code=400, detail="bad url")
    allowed = settings.iptv_image_proxy_allowed_hosts_set
    if parsed.hostname not in allowed:
        log.warning("iptv_image_proxy_blocked_host", host=parsed.hostname)
        raise HTTPException(status_code=403, detail="host not allowed")

    cache = get_cache()
    key = f"iptv:image:{parsed.hostname}:{parsed.path}"
    cached = await cache.get(key)
    if cached is not None:
        body = base64.b64decode(cached["b64"])
        return Response(
            content=body,
            media_type=cached.get("ct", "image/png"),
            headers={"Cache-Control": "public, max-age=86400"},
        )

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(_IMAGE_TIMEOUT_S),
            headers={"User-Agent": settings.iptv_user_agent},
            follow_redirects=True,
        ) as c:
            r = await c.get(decoded)
    except httpx.HTTPError as e:
        log.warning("iptv_image_proxy_fetch_failed", host=parsed.hostname, error=str(e))
        raise HTTPException(status_code=502, detail="upstream image fetch failed") from e

    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"upstream {r.status_code}")
    if len(r.content) > _IMAGE_MAX_BYTES:
        raise HTTPException(status_code=502, detail="upstream image too large")

    ct = r.headers.get("content-type", "image/png").split(";")[0].strip()
    if not ct.startswith("image/"):
        raise HTTPException(status_code=502, detail="upstream content-type not image/*")

    await cache.set(
        key,
        {"b64": base64.b64encode(r.content).decode("ascii"), "ct": ct},
        ttl=_TTL_IMAGE_S,
    )
    return Response(
        content=r.content,
        media_type=ct,
        headers={"Cache-Control": "public, max-age=86400"},
    )


# Re-raise IPTVError subclasses so the global handler (app/middleware/error_handler.py)
# returns the standard ErrorEnvelope. No try/except needed here — errors propagate.
__all__ = ["router", "IPTVError"]
