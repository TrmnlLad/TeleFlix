"""Maps cuevana's `server` field to the matching extractor + defines
failover order.

cuevana's REST sometimes labels the same provider two ways depending on
the endpoint ("voesx" vs "voe", "streamwish" vs "swish"). Normalize on
ingest then look up.
"""

from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

import httpx

from app.logging_config import get_logger

from . import dood, filemoon, netu, streamtape, streamwish, vidhide, voe
from .base import ExtractedStream, ExtractorError
from .browser import extract_via_browser
from .doolat import decode_doolat, is_doolat_url

log = get_logger(__name__)

ExtractorFn = Callable[[str, httpx.AsyncClient], Awaitable[ExtractedStream]]

# Per-provider referer used for browser-driven extraction. Providers
# CDN-gate by `Referer: https://<their host>/` — we pass the most
# likely current public host and let the page's actual redirect chain
# resolve the alias. Browser's network capture records what the player
# actually fetches, regardless of which alias the page lands on.
BROWSER_REFERERS: dict[str, str] = {
    "doodstream": "https://doodstream.com/",
    "streamtape": "https://streamtape.com/",
    "streamwish": "https://streamwish.to/",
    "filemoon": "https://filemoon.sx/",
    "vidhide": "https://vidhide.com/",
    "voe": "https://voe.sx/",
    "voesx": "https://voe.sx/",
    "netu": "https://waaw.to/",
}


async def _maybe_decode_doolat(
    url: str, client: httpx.AsyncClient, *, provider: str
) -> tuple[str, str]:
    """If `url` is a doo.lat fakeplayer wrapper, decode it to the
    underlying provider URL via a single HTTP call (doo.lat exposes
    the decoded URL as a plain `var url = '…'` in its response HTML).

    Returns `(effective_url, effective_referer)`. When we DO decode,
    the referer becomes `https://doo.lat/` — that's what the iframe
    chain would have sent, and providers happily accept it.
    """
    if not is_doolat_url(url):
        return url, ""  # caller uses its own default referer
    try:
        decoded = await decode_doolat(url, client)
    except Exception as e:
        log.warning("doolat_decode_http_error", provider=provider, error=str(e))
        return url, ""
    if not decoded:
        log.warning("doolat_decode_no_url_var", provider=provider, url=url[:80])
        return url, ""
    log.info(
        "doolat_decoded",
        provider=provider,
        from_url=url[:80],
        to_url=decoded[:120],
    )
    return decoded, "https://doo.lat/"


def _wrap_with_browser_fallback(
    http_fn: Callable[[str, httpx.AsyncClient], Awaitable[ExtractedStream]],
    *,
    provider: str,
    referer: str,
) -> ExtractorFn:
    """Try the fast HTTP-only extractor first; on failure fall back to
    the browser-driven extractor. Always decode doo.lat wrappers
    before either attempt."""

    async def _run(url: str, client: httpx.AsyncClient) -> ExtractedStream:
        effective_url, effective_referer = await _maybe_decode_doolat(
            url, client, provider=provider
        )
        try:
            return await http_fn(effective_url, client)
        except (ExtractorError, httpx.HTTPError) as e:
            log.info(
                "cuevana_http_extractor_falling_back",
                provider=provider,
                error=str(e)[:200],
            )
            return await extract_via_browser(
                url=effective_url,
                provider=provider,
                referer=effective_referer or referer,
            )

    return _run


def _browser_only(provider: str, referer: str) -> ExtractorFn:
    async def _run(url: str, client: httpx.AsyncClient) -> ExtractedStream:
        effective_url, effective_referer = await _maybe_decode_doolat(
            url, client, provider=provider
        )
        return await extract_via_browser(
            url=effective_url,
            provider=provider,
            referer=effective_referer or referer,
        )

    return _run


# Canonical name → extractor.
#
# streamwish/filemoon/vidhide ship a JS-challenge "Loading..." page,
# which means direct HTTP can never extract from them; streamtape 404s
# to non-browser UAs — those three are browser-only.
#
# doodstream gets the HTTP fast path with browser fallback: when the
# embed URL is a direct doodstream.com page the HTTP extractor returns
# the signed CDN mp4 URL in ~1s. The previous "browser-only" wiring
# was a dead end — doodstream's actual stream URL has NO `.mp4`
# extension in the path (it's `{base}{random}?token=…&expiry=…` ending
# in an alphanumeric token), and the browser's `_is_stream_url` filter
# rejected anything not ending in `.m3u8`/`.mp4`, so the browser path
# could never capture it. Browser fallback is still useful for the
# Cloudflare-protected playmogo redirect chain (when direct HTTP gets
# challenged); the `_is_stream_url` fix in browser.py lets that path
# capture doodstream's CDN URLs now too.
#
# voe + netu still have the HTTP fast path because their pages
# sometimes return the packed player inline without any challenge.
EXTRACTORS: dict[str, ExtractorFn] = {
    "doodstream": _wrap_with_browser_fallback(
        dood.extract, provider="doodstream", referer=BROWSER_REFERERS["doodstream"]
    ),
    "streamtape": _browser_only("streamtape", BROWSER_REFERERS["streamtape"]),
    "streamwish": _browser_only("streamwish", BROWSER_REFERERS["streamwish"]),
    "filemoon": _browser_only("filemoon", BROWSER_REFERERS["filemoon"]),
    "vidhide": _browser_only("vidhide", BROWSER_REFERERS["vidhide"]),
    "voe": _wrap_with_browser_fallback(
        voe.extract, provider="voe", referer=BROWSER_REFERERS["voe"]
    ),
    "voesx": _wrap_with_browser_fallback(
        voe.extract, provider="voe", referer=BROWSER_REFERERS["voe"]
    ),
    "netu": _wrap_with_browser_fallback(
        netu.extract, provider="netu", referer=BROWSER_REFERERS["netu"]
    ),
    "waaw": _wrap_with_browser_fallback(
        netu.extract, provider="netu", referer=BROWSER_REFERERS["netu"]
    ),
    "waawto": _wrap_with_browser_fallback(
        netu.extract, provider="netu", referer=BROWSER_REFERERS["netu"]
    ),
}

# Failover order — most-reliable + fastest first based on observed
# behavior 2026-05-28..29 on cuevana's catalog.
#
# Why doodstream FIRST: its HTTP extractor returns a signed mp4 CDN
# URL in ~1 second for direct doodstream.com pages (the common case).
# When it doesn't (Cloudflare-protected playmogo redirect) it falls
# through to the browser path with the URL-signature recognition we
# added 2026-05-28. Empirically on recent attempts it succeeded for
# episode 1/4 of show 95314 where streamwish+filemoon both failed —
# moving it to the front converts the previous "wait 45s for two
# failures, give up" pattern into "succeed in ~1s if doodstream is
# available."
#
# streamwish/filemoon/vidhide kept as fallback in their previous
# relative order — they're JWPlayer-based and can still work when
# doodstream's URL has been rotated/DMCA'd for a specific title.
# voesx/streamtape/netu remain at the tail (highest historical
# rotation rate, slowest to extract).
FAILOVER_ORDER: list[str] = [
    "doodstream",
    "streamwish",
    "filemoon",
    "vidhide",
    "voesx",
    "streamtape",
    "netu",
]


def normalize_server(name: str) -> str:
    n = name.strip().lower().replace(".", "").replace("-", "").replace("_", "")
    if n in EXTRACTORS:
        return n
    # Common aliases.
    if n.startswith("voe"):
        return "voesx"
    if n.startswith("dood"):
        return "doodstream"
    if n.startswith("strwish") or n.startswith("swish") or n.startswith("hglink"):
        return "streamwish"
    if n.startswith("strtape"):
        return "streamtape"
    if n in {"netu", "waawto", "waaw", "hqq"}:
        return "netu"
    return n


async def extract_with_failover(
    embeds: list[tuple[str, str]],  # [(server_name, url), ...] — in priority order
    client: httpx.AsyncClient,
    *,
    preferred: str | None = None,
    max_attempts: int = 2,
    verify: Callable[[ExtractedStream], Awaitable[None]] | None = None,
) -> tuple[ExtractedStream, list[str]]:
    """Try up to `max_attempts` embeds in priority order; return the
    first one that succeeds. Raises ExtractorError once we've exhausted
    the budget.

    Defaults to 2 — empirically a 90%+ hit rate without burning the
    user on ~150s of patchright spins. If neither of the top-2
    providers works the underlying content is almost always genuinely
    gone (DMCA / rotated CDN), so further iteration doesn't help.

    `preferred` (if given) is tried first regardless of `embeds` order
    AND doesn't consume from the failover-budget — user explicitly
    asked for it, we honor that without compromising the auto path.

    `verify` (if given) runs on each extracted stream before it is
    accepted; raising ExtractorError rejects it and failover continues.
    """
    # Build try-order: preferred first (if it exists in embeds), then
    # the embeds in the order they were passed.
    tried: list[str] = []
    by_server: dict[str, list[str]] = {}
    for name, url in embeds:
        nname = normalize_server(name)
        by_server.setdefault(nname, []).append(url)

    order: list[str] = []
    if preferred:
        pn = normalize_server(preferred)
        if pn in by_server:
            order.append(pn)
    # Then the failover-default order, filtered to what we actually have.
    for name in FAILOVER_ORDER:
        if name in by_server and name not in order:
            order.append(name)
    # Then anything else we have an extractor for but isn't in failover list.
    for name in by_server:
        if name in EXTRACTORS and name not in order:
            order.append(name)

    # Cap to max_attempts. Preferred (if any) always gets its slot;
    # the budget covers the auto-failover providers behind it.
    if preferred and order and order[0] == normalize_server(preferred):
        order = order[: max_attempts + 1] if max_attempts > 0 else order[:1]
    else:
        order = order[:max_attempts]

    # Hard per-attempt safety timeout. Patchright's own NAV_TIMEOUT_MS
    # (30s) + STREAM_WAIT (~22s) + settle (~5s) + lock-wait give a
    # happy-path budget of ~55s per attempt. This wait_for is the
    # OUTER safety net — it only fires when the inner timeouts
    # themselves hang (patchright stuck in CDP queue, page.goto stuck
    # past its declared timeout, bysejikuar-style infinite JS loop).
    # Without it, a single bad URL can hang the whole worker thread.
    # With it, worst-case total = max_attempts × PER_ATTEMPT_TIMEOUT_S.
    PER_ATTEMPT_TIMEOUT_S = 60.0

    last_err: Exception | None = None
    for name in order:
        extractor = EXTRACTORS.get(name)
        if not extractor:
            continue
        for url in by_server[name]:
            tried.append(name)
            try:
                result = await asyncio.wait_for(
                    extractor(url, client),
                    timeout=PER_ATTEMPT_TIMEOUT_S,
                )
                if verify is not None:
                    await verify(result)
                log.info(
                    "cuevana_extract_ok",
                    provider=name,
                    url=url[:80],
                    kind=result.kind,
                )
                return result, tried
            except asyncio.TimeoutError:
                # Patchright hung (anti-bot loop on bysejikuar /
                # filemoon, etc.). Don't let it drain the budget;
                # mark as failure + move to next.
                log.warning(
                    "cuevana_extract_timeout",
                    provider=name,
                    url=url[:80],
                    timeout_s=PER_ATTEMPT_TIMEOUT_S,
                )
                last_err = ExtractorError(
                    f"{name}: extraction exceeded {PER_ATTEMPT_TIMEOUT_S}s — host likely hung"
                )
                continue
            except (ExtractorError, httpx.HTTPError) as e:
                log.warning(
                    "cuevana_extract_failed",
                    provider=name,
                    url=url[:80],
                    error=str(e)[:200],
                )
                last_err = e
                continue

    if last_err is not None:
        raise ExtractorError(
            f"all providers failed (tried {len(tried)}): {last_err}"
        ) from last_err
    raise ExtractorError("no supported providers in embed list")
