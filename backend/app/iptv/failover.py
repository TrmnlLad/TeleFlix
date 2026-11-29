"""3-host failover for the Xtream provider.

See ``iptv technical architecture.md`` §5.3. The picked host is cached for 5
minutes; on connection / 5xx failure the cache is invalidated and the next
host in env-order is tried. 401/403 is treated as a credential issue and
escapes the failover layer (don't keep failing over against your own bad
creds).
"""

from __future__ import annotations

import time

import httpx

from app.cache.factory import get_cache
from app.config import Settings, get_settings
from app.errors import IPTVAllHostsDown
from app.logging_config import get_logger

log = get_logger(__name__)

_HEALTHY_HOST_CACHE_KEY = "iptv:healthy_host"

# Sticky-skip after invalidation. The credential-less probe (below) is
# deliberately lenient — it returns True for ANY HTTP response so it
# doesn't pollute the provider's per-account session counter. The
# tradeoff: when a host's backend is sick (returns 5xx on real m3u8
# requests but still routes /player_api.php), the probe still says
# "healthy" and `healthy_host` keeps picking the same dead host.
#
# This skip list breaks that loop: when `invalidate_host` is called
# (a real upstream call from the proxy or metadata client got 5xx /
# connect-failure), the host is recorded here for
# `_INVALIDATED_SKIP_S` seconds, during which `healthy_host` will pass
# over it and try the next host in the list. After the skip window
# elapses, the host re-enters the rotation — providers recover, and
# we want to use them again when they do.
#
# Without this, observed behavior on the live deployment was: 5xx →
# invalidate → re-pick same host (it probes "healthy") → 5xx again →
# loop indefinitely. Users were locked onto whichever host happened
# to be first in IPTV_HOSTS even when the other three were perfectly
# functional. Tracked as the "20-40 min then stuck on reconnecting"
# pattern in production logs 2026-05-24.
_INVALIDATED_SKIP_S = 90.0
_invalidated_until: dict[str, float] = {}
# Cache the picked host for 6 hours instead of 5 min. Reason: the prior
# 5-min TTL caused a re-probe every 5 min during active streaming. Each
# probe used ``settings.accounts[0]``'s credentials — which collided
# with that account's ACTIVE live stream at the provider. Provider's
# session counter saw probe + live as TWO concurrent sessions, bumped
# past max_connections=1, and 458'd the user's next m3u8 refresh.
# Result observed 2026-05-21: streams died ~18 min in (after roughly
# 3 probe cycles). A 6h TTL means at most one probe per playback
# session; combined with the credential-less probe below, the probe
# can no longer interfere with active streams.
_HEALTHY_HOST_TTL_S = 6 * 60 * 60
# Per-host probe timeout. Kept tight because several probes can run in
# series inside one `healthy_host` call, all charged against the m3u8
# fetch deadline (see `_probe`).
_PROBE_TIMEOUT_S = 3.0


async def _probe(host: str, settings: Settings, client: httpx.AsyncClient) -> bool:
    """Lightweight reachability check for `host` — does NOT use account
    credentials.

    Why no auth: probing with ``settings.accounts[0]``'s creds (the
    prior behavior) registered an extra authenticated session at the
    provider on the SAME account a real user might be streaming on,
    briefly pushing the provider's per-account session counter past
    max_connections=1 and causing "subscription in use elsewhere" 458s
    on the live stream every probe cycle. By making a credential-less
    request, the probe answers "is this host routing HTTP traffic?"
    without touching ANY account's session counter.

    Returns True if the host responds at all with a non-5xx status
    (server is alive and routing — even 401/404 mean it's up). False
    on connect/timeout or 5xx (server itself is sick).

    `settings` is still accepted for ABI compat; the parameter is
    unused in the credential-less probe path.
    """
    _ = settings  # intentionally unused; see docstring
    url = f"{host.rstrip('/')}/player_api.php"
    try:
        # 3s (was 5s): healthy_host may probe several hosts in series
        # before the m3u8 host loop even starts, and that probe time is
        # charged against the caller's fetch deadline. A live host
        # answers in well under 1s; 3s is ample while keeping a dead
        # host from eating most of the budget before any real attempt.
        r = await client.get(url, timeout=_PROBE_TIMEOUT_S)
    except (httpx.ConnectError, httpx.TimeoutException) as e:
        log.warning("iptv_probe_connect_error", iptv_host=host, error=str(e))
        return False
    # 403 = nginx-level block wall (geo/IP). Verified 2026-07-19 against
    # the live provider: healthy hosts (line/vpn/tv.wd) answer the
    # credential-less probe with 511 "Network Authentication Required";
    # es/gr/it answer a bare nginx 403 HTML page — and those same hosts
    # 403 EVERY authenticated request too, player_api included. Treating
    # 403 as "up and routing" (the old behavior) let a blocked host win
    # the probe and get cached as THE healthy host for 6 hours, burning
    # attempt #1 of every fetch-deadline-bounded host walk on a host
    # that can never serve us.
    if r.status_code == 403:
        log.warning("iptv_probe_403_blocked", iptv_host=host)
        return False
    # Any OTHER HTTP response = host is up and routing. Xtream providers
    # return 511 "Network Authentication Required" to unauthenticated
    # requests (their way of saying "valid host, you need creds") —
    # that's healthy from our POV. Even 500/502/504 from the provider
    # are usually transient upstream blips that resolve on the actual
    # m3u8 fetch; we don't want failover ping-ponging hosts on transient
    # 5xx. Only flat-out connect-refused/timeout (caught above) and the
    # 403 block wall are a real "this host is dead, move on".
    return True


def _is_skipped(host: str) -> bool:
    """True if `host` is in the sticky-skip window from a recent
    invalidation. Self-prunes expired entries.
    """
    expires_at = _invalidated_until.get(host)
    if expires_at is None:
        return False
    if expires_at > time.monotonic():
        return True
    _invalidated_until.pop(host, None)
    return False


async def healthy_host(client: httpx.AsyncClient, *, settings: Settings | None = None) -> str:
    """Return a host that responds to a credential-less probe. Caches
    the winner for ``_HEALTHY_HOST_TTL_S``.

    Sticky-skip aware: when iterating, hosts that were invalidated
    within the last ``_INVALIDATED_SKIP_S`` are skipped — even if their
    probe would say "healthy" (the probe is intentionally too lenient
    to catch backend-tier failures; see _probe docstring). After the
    skip window elapses they re-enter the rotation.

    Falls back to a skipped host only if EVERY non-skipped host failed
    its probe (network partition, all hosts genuinely down). Better to
    try a probably-sick host than to flat-out fail.

    Raises IPTVAllHostsDown if no host responds at all (skipped or not).
    """
    settings = settings or get_settings()
    cache = get_cache()
    cached = await cache.get(_HEALTHY_HOST_CACHE_KEY)
    if isinstance(cached, str) and cached and not _is_skipped(cached):
        return cached
    hosts = settings.iptv_hosts_list
    if not hosts:
        raise IPTVAllHostsDown("No IPTV hosts configured (set IPTV_HOSTS).")
    fallback: str | None = None  # last-resort: a host that probes OK but is skipped
    for host in hosts:
        if not await _probe(host, settings, client):
            continue
        if _is_skipped(host):
            if fallback is None:
                fallback = host
            continue
        await cache.set(_HEALTHY_HOST_CACHE_KEY, host, ttl=_HEALTHY_HOST_TTL_S)
        log.info("iptv_healthy_host_selected", iptv_host=host)
        return host
    # No non-skipped host probed healthy. Use the skipped one rather
    # than fail outright — provider may have recovered between
    # invalidation and now.
    if fallback is not None:
        # Don't write to cache — we WANT the next call to re-probe
        # past the skip window and find a non-skipped host.
        log.warning("iptv_healthy_host_fallback_to_skipped", iptv_host=fallback)
        return fallback
    raise IPTVAllHostsDown(
        f"No healthy host among {len(hosts)} configured",
        details={"hosts": hosts},
    )


async def demote_healthy_host(host: str) -> None:
    """Drop ``host`` from the healthy-host cache WITHOUT sticky-skip.

    For auth-level 403s: a 403 is usually a per-channel geo rejection
    (not host-dead), so sticky-skipping would be too aggressive — but
    if the 403 host is the CACHED healthy host, leaving it cached means
    every fetch keeps spending attempt #1 on it for up to 6 hours. A
    demote forces the next ``healthy_host`` call to re-probe; the fixed
    probe (403 = blocked) then refuses a block-walled host, while a
    genuinely healthy host that 403'd one channel simply re-wins the
    probe and is re-cached — one extra probe round, no harm.
    """
    cache = get_cache()
    cached = await cache.get(_HEALTHY_HOST_CACHE_KEY)
    if cached == host:
        await cache.delete(_HEALTHY_HOST_CACHE_KEY)
        log.info("iptv_healthy_host_demoted_403", iptv_host=host)


async def invalidate_host(host: str) -> None:
    """Drop the cached healthy_host and mark this host for sticky-skip.
    Next call to `healthy_host` will pick a different host (or fall back
    to this one only if every other host is also down).
    """
    _invalidated_until[host] = time.monotonic() + _INVALIDATED_SKIP_S
    cache = get_cache()
    cached = await cache.get(_HEALTHY_HOST_CACHE_KEY)
    if cached == host:
        await cache.delete(_HEALTHY_HOST_CACHE_KEY)
    log.info(
        "iptv_healthy_host_invalidated",
        iptv_host=host,
        skip_for_s=_INVALIDATED_SKIP_S,
    )


# ── Pool-wide "all hosts down" backoff (2026-06-10 rate-limit fix) ──
# When a single m3u8 fetch finds EVERY configured host transient-dead,
# the natural failure mode is a thundering herd: ~8 concurrent player
# refreshes (2 TVs × the player's ~6-10s manifest cadence × in-flight
# retries) each re-probe all 4 dead hosts every few seconds. That
# re-hammering keeps the provider's nginx tier and per-account session
# counters pinned — a primary driver of the 458 storms. This short
# global cooldown lets a SINGLE fetch's "everything is down" verdict
# suppress the redundant re-probes from sibling requests for a beat,
# then everyone re-probes together. Kept short so a recovered pool
# resumes fast; the first clean fetch clears it outright.
# Was 4s — far shorter than LivePage's circuit retry (~30s), so every
# auto-retry re-walked the full host list and re-poisoned the provider.
# 30s matches retry_after_s for all_hosts_transient.
_ALL_HOSTS_DOWN_COOLDOWN_S = 30.0
_all_hosts_down_until: float = 0.0


def note_all_hosts_down() -> None:
    """Record that a fetch just found every host transient-dead. Arms
    the pool-wide cooldown read by ``all_hosts_cooling``.
    """
    global _all_hosts_down_until
    _all_hosts_down_until = time.monotonic() + _ALL_HOSTS_DOWN_COOLDOWN_S


def all_hosts_cooling() -> float:
    """Seconds remaining on the pool-wide all-hosts-down cooldown, or
    0.0 if not cooling. Self-prunes on expiry.
    """
    global _all_hosts_down_until
    if _all_hosts_down_until <= 0.0:
        return 0.0
    remaining = _all_hosts_down_until - time.monotonic()
    if remaining <= 0.0:
        _all_hosts_down_until = 0.0
        return 0.0
    return remaining


def clear_all_hosts_down() -> None:
    """Drop the pool-wide cooldown — called on any clean fetch so a
    recovered pool serves the next request immediately.
    """
    global _all_hosts_down_until
    _all_hosts_down_until = 0.0


def reset_for_tests() -> None:
    _invalidated_until.clear()
    clear_all_hosts_down()
