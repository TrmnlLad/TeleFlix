"""Shared HTTP client for repelisplus — `curl_cffi` (Chrome TLS) for
all of repelisplus's HTML endpoints + an on-demand patchright warmer
that produces a `cf_clearance` cookie when CF challenges us.

Why: every page on repelisplus.buzz is behind Cloudflare's interactive
challenge. `curl_cffi` alone gets 403 'Just a moment'. But once a real
browser has solved the challenge ONCE, the `cf_clearance` cookie it
emits lets subsequent `curl_cffi` requests pass through. This module
warms that cookie via patchright the first time we need it, caches it
for 30 minutes (CF's default expiry), and exposes a `get()` that
transparently uses it.

End-to-end this means: ONE patchright session per host per 30 min,
then dozens of `curl_cffi` requests against that host — fast and clean.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from urllib.parse import urlsplit

from curl_cffi import requests as cf_requests

from app.extractors import browser_pool, browser_pool_nodriver, cf_proxy
from app.logging_config import get_logger

log = get_logger(__name__)

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# CF clearance lasts ~30 min from CF's side; we refresh slightly earlier.
_COOKIE_TTL_S = 25 * 60

# Per-host cookie store: {host: (cookies_dict, expiry_unix_ts)}.
_cookie_jar: dict[str, tuple[dict[str, str], float]] = {}


def _is_cf_wall(html: str) -> bool:
    """Heuristic: CF's 'Just a moment...' interstitial."""
    return (
        "Just a moment" in html
        or "Performing security verification" in html
        or "__cf_chl_tk" in html
    )


async def _warm_cf(host: str) -> dict[str, str]:
    """Solve Cloudflare's challenge for `host` and return the cookie
    dict — caller stores it in `_cookie_jar`.

    Engine selection: nodriver primary (`TELEFLIX_USE_NODRIVER=1`),
    patchright fallback. Why nodriver: it drives Chrome via raw CDP
    with no `--enable-automation` / no `navigator.webdriver` —
    Cloudflare's challenge JS detects patchright more often than
    nodriver and refuses to issue `cf_clearance`. Empirically with
    patchright we get `has_clearance=False` ~30% of the time on
    repelisplus.buzz, which kicks off a retry-storm and ultimately
    surfaces as "cannot resolve repelis upstream". Nodriver passes
    the challenge cleanly on the first try.

    Both engines fall back to ONLY the seed cookies (no cf_clearance)
    if the challenge never settles — downstream curl_cffi may still
    pass with just curl_cffi's TLS impersonation + the seed cookies
    in some cases.
    """
    log.info("repelisplus_cf_warming", host=host)

    if browser_pool_nodriver.is_enabled():
        try:
            return await _warm_cf_via_nodriver(host)
        except Exception as e:
            log.warning(
                "repelisplus_cf_warm_nodriver_failed_falling_to_patchright",
                host=host,
                error=str(e)[:140],
            )
            # fall through to patchright

    return await _warm_cf_via_patchright(host)


async def _warm_cf_via_nodriver(host: str) -> dict[str, str]:
    """CDP-direct CF challenge solve. Returns the cookie dict."""
    import nodriver as uc  # noqa: F401 — import-test
    from nodriver import cdp

    async with browser_pool_nodriver.lease_tab() as tab:
        await tab.send(cdp.network.enable())
        try:
            await asyncio.wait_for(
                tab.get(f"https://{host}/"), timeout=45.0
            )
        except Exception as e:
            log.warning(
                "repelisplus_cf_warm_nodriver_nav_err",
                host=host,
                error=str(e)[:140],
            )

        # Poll page.title — once "Just a moment" disappears, CF has
        # cleared us. Most challenges resolve in 4–10s.
        for _ in range(12):
            await asyncio.sleep(1.5)
            with suppress(Exception):
                title = await asyncio.wait_for(
                    tab.evaluate("document.title"), timeout=2.0
                )
                if isinstance(title, str) and "Just a moment" not in title:
                    break

        cookies: dict[str, str] = {}
        with suppress(Exception):
            # `cdp.network.get_cookies()` returns List[Cookie] DIRECTLY
            # (the generator's return value), NOT wrapped in a dict.
            # Each Cookie is a dataclass with .name/.value/.domain.
            cookie_list = await tab.send(
                cdp.network.get_cookies(urls=[f"https://{host}/"])
            )
            # Fall back to get_all_cookies if URL-filtered list is empty
            # — some nodriver versions return [] for the URL filter
            # variant even when cookies exist for that host.
            if not cookie_list:
                cookie_list = await tab.send(cdp.network.get_all_cookies())
            for c in cookie_list or []:
                name = getattr(c, "name", None)
                value = getattr(c, "value", None)
                domain = (getattr(c, "domain", "") or "").lstrip(".")
                if not name or value is None:
                    continue
                # When we fell back to get_all_cookies, filter by domain.
                # Cookie domain typically matches host exactly or as a
                # `.host` suffix (e.g. `.repelisplus.buzz` for the apex
                # to apply to subdomains).
                if domain and host and not (
                    domain == host or host.endswith("." + domain) or domain.endswith("." + host)
                ):
                    continue
                cookies[name] = value

    log.info(
        "repelisplus_cf_warmed",
        host=host,
        engine="nodriver",
        cookie_count=len(cookies),
        has_clearance="cf_clearance" in cookies,
    )
    return cookies


async def _warm_cf_via_patchright(host: str) -> dict[str, str]:
    """Patchright fallback for CF challenge solve."""
    async with browser_pool.lease_page() as page:
        try:
            await page.goto(
                f"https://{host}/",
                wait_until="domcontentloaded",
                timeout=45_000,
            )
        except Exception as e:
            log.warning("repelisplus_cf_warm_nav_err", host=host, error=str(e))
        for _ in range(8):
            await asyncio.sleep(1.5)
            with suppress(Exception):
                if "Just a moment" not in (await page.title()):
                    break
        cookies: dict[str, str] = {}
        with suppress(Exception):
            cookie_list = await page.context.cookies([f"https://{host}/"])
            cookies = {c["name"]: c["value"] for c in cookie_list}
    log.info(
        "repelisplus_cf_warmed",
        host=host,
        engine="patchright",
        cookie_count=len(cookies),
        has_clearance="cf_clearance" in cookies,
    )
    return cookies


async def _cookies_for(host: str) -> dict[str, str]:
    """Return a valid cookie dict for `host`, warming if needed."""
    now = time.time()
    cached = _cookie_jar.get(host)
    if cached and cached[1] > now:
        return cached[0]
    cookies = await _warm_cf(host)
    _cookie_jar[host] = (cookies, now + _COOKIE_TTL_S)
    return cookies


async def http_get(
    url: str,
    *,
    referer: str | None = None,
    extra_headers: dict[str, str] | None = None,
    needs_cf: bool = True,
    impersonate: str = "chrome131",
    timeout: float = 15.0,
) -> cf_requests.Response:
    """Fetch `url` via curl_cffi with optional CF clearance reuse +
    optional CF-Worker rewrite for IP-blocked CDN hosts.

    Decision tree:
      1. If `cf_proxy.should_proxy(url)` → rewrite via Worker. We DON'T
         need CF clearance for the Worker URL itself (different host),
         and the worker re-emits with the right headers.
      2. Else if `needs_cf` and host is CF-protected → warm clearance
         + use it as cookies on direct fetch.
      3. Else → plain curl_cffi fetch.

    On a 403 / CF-wall response from direct fetch, re-warm + retry once.
    """
    host = (urlsplit(url).hostname or "").lower()

    via_worker = cf_proxy.should_proxy(url)
    fetch_url = cf_proxy.proxify(url) if via_worker else url

    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "es-419,es;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
    }
    if via_worker:
        # Worker reads X-* headers, applies as real Referer/UA upstream.
        headers.update(
            cf_proxy.headers_for_proxy(
                referer=referer, user_agent=DEFAULT_UA, cookies=None
            )
        )
    else:
        headers["User-Agent"] = DEFAULT_UA
        if referer:
            headers["Referer"] = referer
    if extra_headers:
        headers.update(extra_headers)

    cookies: dict[str, str] = {}
    if not via_worker and needs_cf and host:
        cookies = await _cookies_for(host)

    def _do_get(_cookies: dict[str, str]) -> cf_requests.Response:
        return cf_requests.get(
            fetch_url,
            headers=headers,
            cookies=_cookies,
            impersonate=impersonate,
            timeout=timeout,
        )

    resp = await asyncio.to_thread(_do_get, cookies)
    if (
        not via_worker
        and needs_cf
        and (resp.status_code == 403 or _is_cf_wall(resp.text))
    ):
        log.info("repelisplus_cf_retry", host=host, status=resp.status_code)
        cookies = await _warm_cf(host)
        _cookie_jar[host] = (cookies, time.time() + _COOKIE_TTL_S)
        resp = await asyncio.to_thread(_do_get, cookies)
    return resp
