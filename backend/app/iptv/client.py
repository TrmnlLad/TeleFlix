"""Xtream-Codes JSON API client (failover-aware).

Thin async wrapper over httpx.AsyncClient that targets the metadata surface of
the provider's ``player_api.php`` endpoint. The companion stream proxy in
``app/api/iptv_stream_proxy.py`` is a separate concern with a different httpx
client (long timeouts, no follow_redirects) and lives there.

See ``iptv technical architecture.md`` §5.2 / §5.3.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.config import Settings, get_settings
from app.errors import IPTVUnauthorized, IPTVUnavailable
from app.iptv import failover
from app.iptv.accounts import Account
from app.iptv.models import AuthInfo, Category, LiveChannel
from app.logging_config import get_logger

log = get_logger(__name__)

_metadata_client: httpx.AsyncClient | None = None
_xtream: "Xtream | None" = None


def _get_client() -> httpx.AsyncClient:
    """One AsyncClient for all metadata calls.

    Keep-alive is disabled (max_keepalive_connections=0): empirically the provider's
    nginx returns 404 on the *second* request reusing the same TCP connection
    (probed 2026-04-27 against candycloudtrex.fyi — first GET 200, immediate second
    GET 404, third GET with `Connection: close` 200 again). Forcing a fresh
    connection per call is slightly slower but reliable.
    """
    global _metadata_client
    if _metadata_client is None:
        settings = get_settings()
        _metadata_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.iptv_request_timeout_s),
            headers={"User-Agent": settings.iptv_user_agent},
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
    return _metadata_client


async def close_metadata_client() -> None:
    """Called from the FastAPI lifespan finally-block."""
    global _metadata_client
    if _metadata_client is not None:
        await _metadata_client.aclose()
        _metadata_client = None


class Xtream:
    """Failover-aware metadata client. Use ``get_xtream()`` for the singleton.

    Bound to a specific pool ``Account`` for credential resolution. The
    metadata catalogue is assumed identical across pool accounts (they
    share the upstream provider), so the singleton uses
    ``settings.accounts[0]`` — see ``get_xtream`` below.
    """

    def __init__(self, account: Account, settings: Settings | None = None) -> None:
        self._account = account
        self._settings = settings or get_settings()

    async def auth(self) -> AuthInfo:
        data = await self._call_action(action=None)
        return AuthInfo.model_validate(data or {})

    async def live_categories(self) -> list[Category]:
        data = await self._call_action("get_live_categories")
        return [Category.model_validate(c) for c in (data or [])]

    async def live_streams(self, category_id: str | int | None = None) -> list[LiveChannel]:
        params: dict[str, str] = {}
        if category_id is not None:
            params["category_id"] = str(category_id)
        data = await self._call_action("get_live_streams", **params)
        return [LiveChannel.model_validate(c) for c in (data or [])]

    async def _call_action(self, action: str | None = None, **extra: str) -> Any:
        client = _get_client()
        last_error: Exception | None = None
        for _attempt in range(2):
            host = await failover.healthy_host(client, settings=self._settings)
            url = f"{host.rstrip('/')}/player_api.php"
            params = {
                "username": self._account.username,
                "password": self._account.password,
            }
            if action:
                params["action"] = action
            params.update(extra)
            try:
                r = await client.get(url, params=params)
            except (httpx.ConnectError, httpx.TimeoutException) as e:
                log.warning(
                    "iptv_call_connect_error",
                    iptv_host=host,
                    iptv_action=action,
                    error=str(e),
                )
                last_error = e
                await failover.invalidate_host(host)
                continue
            if r.status_code in (401, 403):
                raise IPTVUnauthorized(
                    f"Provider auth rejected for action={action!r}: {r.status_code}",
                    details={"iptv_action": action, "status_code": r.status_code},
                )
            if r.status_code >= 500:
                log.warning(
                    "iptv_call_5xx",
                    iptv_host=host,
                    iptv_action=action,
                    status=r.status_code,
                )
                last_error = IPTVUnavailable(
                    f"Provider {r.status_code} for action={action!r}",
                    details={"iptv_action": action, "status_code": r.status_code},
                )
                await failover.invalidate_host(host)
                continue
            if r.status_code != 200:
                raise IPTVUnavailable(
                    f"Provider returned {r.status_code} for action={action!r}",
                    details={"iptv_action": action, "status_code": r.status_code},
                )
            try:
                return r.json() if r.content else None
            except ValueError as e:
                raise IPTVUnavailable(
                    f"Provider returned non-JSON for action={action!r}",
                    details={"iptv_action": action},
                ) from e
        # Both hosts (or all available hosts via failover.healthy_host) failed.
        raise IPTVUnavailable(
            f"All hosts unavailable for action={action!r}",
            details={"iptv_action": action, "last_error": str(last_error) if last_error else None},
        )


def get_xtream() -> Xtream:
    """Singleton metadata client bound to ``settings.accounts[0]``.

    All pool accounts share the same upstream catalogue; per-account
    metadata sharding is a future v2 concern. Reset between deploys via
    ``reset_xtream_for_tests`` so a hot pool reconfig doesn't leak.
    """
    global _xtream
    if _xtream is None:
        settings = get_settings()
        _xtream = Xtream(account=settings.accounts[0], settings=settings)
    return _xtream


def reset_xtream_for_tests() -> None:
    global _xtream
    _xtream = None
