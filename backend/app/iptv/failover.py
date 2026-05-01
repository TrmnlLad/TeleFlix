"""3-host failover for the Xtream provider.

See ``iptv technical architecture.md`` §5.3. The picked host is cached for 5
minutes; on connection / 5xx failure the cache is invalidated and the next
host in env-order is tried. 401/403 is treated as a credential issue and
escapes the failover layer (don't keep failing over against your own bad
creds).
"""

from __future__ import annotations

import httpx

from app.cache.factory import get_cache
from app.config import Settings, get_settings
from app.errors import IPTVAllHostsDown, IPTVUnauthorized
from app.logging_config import get_logger

log = get_logger(__name__)

_HEALTHY_HOST_CACHE_KEY = "iptv:healthy_host"
_HEALTHY_HOST_TTL_S = 300


async def _probe(host: str, settings: Settings, client: httpx.AsyncClient) -> bool:
    """Return True if `host` returns user_info.status == 'Active' on auth.

    Probes with ``settings.accounts[0]`` — host health is account-agnostic
    in practice (pooled accounts share the upstream provider), and probing
    every account on every cache miss would multiply the connection
    overhead for no signal gain.

    Raises IPTVUnauthorized on 401/403 — caller must surface that, since rotating
    hosts won't help against bad credentials.
    """
    url = f"{host.rstrip('/')}/player_api.php"
    primary = settings.accounts[0]
    params = {"username": primary.username, "password": primary.password}
    try:
        r = await client.get(url, params=params)
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        log.warning("iptv_probe_connect_error", iptv_host=host, error=str(e))
        return False
    if r.status_code in (401, 403):
        raise IPTVUnauthorized(
            f"Provider auth rejected at {host}: {r.status_code}",
            details={"iptv_host": host, "status_code": r.status_code},
        )
    if r.status_code != 200:
        log.warning("iptv_probe_bad_status", iptv_host=host, status=r.status_code)
        return False
    try:
        data = r.json()
    except ValueError:
        return False
    user = data.get("user_info") or {} if isinstance(data, dict) else {}
    return bool(user.get("status") == "Active")


async def healthy_host(client: httpx.AsyncClient, *, settings: Settings | None = None) -> str:
    """Return a host that 200's an auth probe. Caches the winner for 5 min.

    Raises IPTVAllHostsDown if none of the configured hosts respond.
    Raises IPTVUnauthorized if a host returns 401/403 (creds, not host).
    """
    settings = settings or get_settings()
    cache = get_cache()
    cached = await cache.get(_HEALTHY_HOST_CACHE_KEY)
    if isinstance(cached, str) and cached:
        return cached
    hosts = settings.iptv_hosts_list
    if not hosts:
        raise IPTVAllHostsDown("No IPTV hosts configured (set IPTV_HOSTS).")
    for host in hosts:
        if await _probe(host, settings, client):
            await cache.set(_HEALTHY_HOST_CACHE_KEY, host, ttl=_HEALTHY_HOST_TTL_S)
            log.info("iptv_healthy_host_selected", iptv_host=host)
            return host
    raise IPTVAllHostsDown(
        f"No healthy host among {len(hosts)} configured",
        details={"hosts": hosts},
    )


async def invalidate_host(host: str) -> None:
    """Drop the cached healthy_host if it matches; next call re-probes."""
    cache = get_cache()
    cached = await cache.get(_HEALTHY_HOST_CACHE_KEY)
    if cached == host:
        await cache.delete(_HEALTHY_HOST_CACHE_KEY)
        log.info("iptv_healthy_host_invalidated", iptv_host=host)
