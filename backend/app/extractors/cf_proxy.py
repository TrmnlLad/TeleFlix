"""Optional Cloudflare-Worker forward-proxy for IP-blocked CDN hosts.

When `TELEFLIX_CF_PROXY` is set to a deployed worker URL, fetches to
known IP-allowlisted CDNs (netu.tv / cfglobalcdn / playmogo / etc.)
are rewritten to go through the worker. The worker re-emits the
request from Cloudflare's edge IPs, which those CDNs trust because
CF is their own infrastructure.

This is a non-invasive addition: when `TELEFLIX_CF_PROXY` is unset,
`proxify()` returns the URL unchanged and the system behaves exactly
like before.

Design notes:
- We never proxy *all* fetches — only hosts in `IP_BLOCKED_HOSTS`.
  Cuevana's normal extraction (streamwish via playnixes etc.) often
  works fine direct; proxying everything would waste worker quota.
- The proxy is path-agnostic on its end (it forwards any URL on the
  allowlist) so a single deployed worker handles BOTH cuevana's
  IP-blocked CDNs AND repelisplus's netu chain.
"""

from __future__ import annotations

import os
from urllib.parse import quote, urlsplit

# Hosts known to silently drop TLS handshakes from datacenter IPs.
# When the worker is configured, fetches to these go through it.
IP_BLOCKED_HOSTS: frozenset[str] = frozenset(
    {
        "cfglobalcdn.com",
        "netu.tv",
        "latlat.xyz",
        "ibra.lat",
        "sv2.ibra.lat",
        "sv3.ibra.lat",
        "nupload.me",
        "waaw.tv",
        "waaw.to",
        # streamwish + voe alias rotations whose CDN sometimes IP-blocks
        # (playnixes is usually fine, but we've seen sporadic blocks on
        # the more obscure CDN rotations — proxify defensively).
        "playmogo.com",
        # Observed 2026-07-22: streamwish resolved to this CDN and every
        # direct playlist fetch died with curl (28) "timed out after
        # 10001ms with 0 bytes received" — the textbook datacenter-IP
        # TLS drop. Seeded here so the first attempt goes via the Worker
        # rather than eating a 10s timeout before `mark_blocked` learns it.
        "hglamioz.com",
    }
)

# Hosts that must ALWAYS be fetched direct, never through the Worker.
#
# doodstream's CDN (`*.cloudatacdn.com`) signs each mp4 URL for the IP that
# called /pass_md5, and the Worker's ALLOWED_HOSTS (tools/cf-worker-proxy)
# doesn't list it either, so a Worker-routed fetch is a guaranteed 403.
# Before this list existed, one slow first byte on dood's throttled CDN got
# the node learned as "blocked" by `mark_blocked`, and from then on every
# play from that node returned 403 until the backend restarted (seen
# 2026-12-22 on s822nfg.cloudatacdn.com, series 95314 S3E5).
NEVER_PROXY_HOSTS: frozenset[str] = frozenset({"cloudatacdn.com"})

# Hosts learned at RUNTIME via `mark_blocked()` after a direct fetch showed
# the IP-block signature. Merged into `_host_is_blocked` alongside the static
# list above. Cleared on restart, which is fine — it re-learns in one request.
_RUNTIME_BLOCKED_HOSTS: set[str] = set()

# A SUBSET of IP_BLOCKED_HOSTS — providers whose content even our CF
# Worker can't reach because netu.tv's origin firewall blocks
# Cloudflare's own outbound IPs (verified 2026-05-20: Worker →
# cfglobalcdn.com returns HTTP 523 origin-unreachable). These get
# filtered out of the embed lists entirely so the user doesn't see
# broken chips or trigger doomed extraction attempts.
#
# `nupload.me` direct (`/watch/{id}`) is NOT in this list — it uses
# a different storage backend that's reachable when content exists.
DEAD_NETU_HOSTS: frozenset[str] = frozenset(
    {
        "netu.tv",
        "waaw.tv",
        "waaw.to",
    }
)


def is_dead_provider(url: str, server: str = "") -> bool:
    """True iff the URL/server is in the netu-routed dead-end chain.

    Use at the embed-list construction layer (cuevana._build_embeds,
    repelisplus.fetch_embeds) to drop these embeds before any UI ever
    shows them. Independent of TELEFLIX_CF_PROXY — these are dead
    regardless of whether the proxy is configured."""
    if not url:
        return False
    lower = url.lower()
    if any(h in lower for h in DEAD_NETU_HOSTS):
        return True
    s = server.lower()
    if s in ("netu", "waaw", "waawto"):
        return True
    return False


def _proxy_url() -> str | None:
    """Read the worker URL from env. Lazy-read so .env changes apply
    without restart-time caching surprises."""
    url = os.environ.get("TELEFLIX_CF_PROXY", "").strip()
    return url.rstrip("/") if url else None


def _matches(host: str, names: frozenset[str] | set[str]) -> bool:
    return host in names or any(host.endswith("." + n) for n in names)


def never_proxy(url: str) -> bool:
    """True for hosts whose URLs only work fetched direct (see NEVER_PROXY_HOSTS)."""
    host = host_of(url)
    return bool(host) and _matches(host, NEVER_PROXY_HOSTS)


def _host_is_blocked(host: str) -> bool:
    h = host.lower()
    if _matches(h, NEVER_PROXY_HOSTS):
        return False
    if h in IP_BLOCKED_HOSTS or h in _RUNTIME_BLOCKED_HOSTS:
        return True
    for blocked in IP_BLOCKED_HOSTS:
        if h.endswith("." + blocked):
            return True
    return False


def is_configured() -> bool:
    """True iff a worker URL is set (whether or not the host needs it)."""
    return _proxy_url() is not None


def can_proxy(url: str) -> bool:
    """True iff a failed direct fetch of `url` may be retried via the Worker."""
    return is_configured() and not never_proxy(url)


def host_of(url: str) -> str:
    """Lowercased hostname, or "" when unparseable."""
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def mark_blocked(url: str) -> bool:
    """Record that a host just exhibited the IP-block signature (TLS
    handshake dropped / connect timeout / zero bytes) so subsequent
    fetches route through the Worker on the FIRST attempt instead of
    burning another `http_timeout_s` on a doomed direct connect.

    Returns True when the host was newly learned (worth logging).

    Why this exists: `IP_BLOCKED_HOSTS` is a static list, but streamwish
    and voe rotate CDN aliases constantly — `hglamioz.com` blocked us on
    2026-07-22 while its sibling `playmogo.com` was already listed. A
    static list is permanent whack-a-mole; learning at runtime covers
    every future rotation automatically. Process-local and deliberately
    unbounded-but-tiny (one short string per CDN alias ever seen).
    """
    host = host_of(url)
    if not host or _host_is_blocked(host) or _matches(host, NEVER_PROXY_HOSTS):
        return False
    _RUNTIME_BLOCKED_HOSTS.add(host)
    return True


def is_runtime_learned(url: str) -> bool:
    """True iff the host is Worker-routed only because `mark_blocked` learned it."""
    return host_of(url) in _RUNTIME_BLOCKED_HOSTS


def unmark_blocked(url: str) -> bool:
    """Forget a runtime-learned host, e.g. after the Worker also failed for it
    and a direct fetch worked. Static IP_BLOCKED_HOSTS are never touched."""
    host = host_of(url)
    if host in _RUNTIME_BLOCKED_HOSTS:
        _RUNTIME_BLOCKED_HOSTS.discard(host)
        return True
    return False


def should_proxy(url: str) -> bool:
    """True iff this URL targets an IP-blocked host AND the worker
    is configured. Caller decides whether to rewrite."""
    proxy = _proxy_url()
    if not proxy:
        return False
    host = host_of(url)
    if not host:
        return False
    return _host_is_blocked(host)


def proxify(url: str) -> str:
    """Return the worker-wrapped URL when applicable, else the original.

    The worker receives the target via `?u=` and reads `X-UA` /
    `X-Referer` / `X-Cookie` headers (set by caller) to reproduce the
    auth context the CDN expects.
    """
    if not should_proxy(url):
        return url
    proxy = _proxy_url()
    if not proxy:
        return url
    return f"{proxy}/?u={quote(url, safe='')}"


def via_worker(url: str) -> str | None:
    """The Worker-wrapped URL whether or not the host is listed as blocked
    (for a retry after a dropped direct connection), or None if no Worker
    is configured or the host must stay direct."""
    proxy = _proxy_url()
    if not proxy or never_proxy(url):
        return None
    return f"{proxy}/?u={quote(url, safe='')}"


def headers_for_proxy(
    *,
    referer: str | None = None,
    user_agent: str | None = None,
    cookies: str | None = None,
) -> dict[str, str]:
    """Translate the standard upstream headers into the X-* meta
    headers our worker reads. Use this when you've called `proxify()`
    on a URL — pass the SAME headers you'd send direct to the CDN,
    but renamed so the worker forwards them properly."""
    h: dict[str, str] = {}
    if user_agent:
        h["X-UA"] = user_agent
    if referer:
        h["X-Referer"] = referer
    if cookies:
        h["X-Cookie"] = cookies
    return h
