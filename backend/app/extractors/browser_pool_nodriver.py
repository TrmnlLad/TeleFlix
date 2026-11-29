"""nodriver-based browser pool — opt-in alternative to patchright.

Why exists: patchright's stealth tweaks fail against commercial-grade
fingerprinting (adsco.re / DataDome / Akamai equivalents) that
repelisplus, nupload, and waaw deploy. We verified empirically:
patchright navigates to a repelisplus episode page + clicks the
Latino tab → ZERO `.m3u8` requests fire. The anti-bot script
detects automation and refuses to populate the player iframe.

`nodriver` (the modern successor to undetected-chromedriver) drives
Chrome via raw CDP (Chrome DevTools Protocol) without going through
the Playwright/Selenium bridges that bot detectors check for. It:

  - Doesn't set `--enable-automation` or `--remote-debugging-port`
    (uses --remote-debugging-pipe which is invisible to JS-side checks)
  - Doesn't leak `navigator.webdriver = true`
  - Doesn't fingerprint as CDP-controlled to `chrome.runtime` probes
  - Passes bot.sannysoft.com / browserscan.net cleanly

Activate by setting `TELEFLIX_USE_NODRIVER=1` in the backend env. When
unset (default), repelisplus extraction falls back to the existing
patchright pool — preserving cuevana's known-working flow.

Concurrency model mirrors patchright pool: one persistent browser
context, asyncio lock around tab creation, fresh tab per lease.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from app.logging_config import get_logger

log = get_logger(__name__)


def is_enabled() -> bool:
    """True iff env opts into nodriver. Default off — patchright
    remains the workhorse for cuevana, nodriver is repelisplus-only."""
    return os.environ.get("TELEFLIX_USE_NODRIVER", "").strip() in (
        "1",
        "true",
        "yes",
        "on",
    )


_lock = asyncio.Lock()
_browser: Any | None = None

# Tab-close + browser-probe timeouts. Without these, a hung Chromium
# wedges the pool lock and every subsequent request hangs forever.
_PROBE_TIMEOUT_S = 5.0
_CLOSE_TIMEOUT_S = 5.0

# Idle lifetime. A pooled Chromium with ~6 renderer processes costs real
# RAM/CPU on the Mac mini, and it was previously immortal: once launched it
# lived until backend shutdown (observed 19min idle, 6 live renderers).
# Relaunch costs ~1s, so reaping an idle browser is nearly free.
_IDLE_SHUTDOWN_S = float(os.environ.get("TELEFLIX_BROWSER_IDLE_S", "180"))
_REAPER_INTERVAL_S = 30.0

_last_used: float = 0.0
_reaper_task: asyncio.Task[None] | None = None


def _touch() -> None:
    global _last_used
    _last_used = time.monotonic()


async def _sweep_stray_tabs(browser: Any) -> int:
    """Close every tab except one blank keep-alive. Returns count closed.

    THE popup leak: ad scripts on the embed pages spawn tabs via
    `window.open()` / `target=_blank`, but `lease_tab` only closed the tab
    IT created. Every popup therefore outlived its extraction — still
    executing ad JS, still holding a renderer, and still free to spawn
    further popups. That is why windows kept appearing long after a
    successful stream, and why an idle pool still showed 6 renderers.

    One blank tab is kept because Chrome exits when its last tab closes;
    keeping it makes the pool reusable without a relaunch.
    """
    try:
        tabs = [t for t in (browser.tabs or [])]
    except Exception:
        return 0
    if not tabs:
        return 0

    def _url(t: Any) -> str:
        try:
            return (t.url or "").lower()
        except Exception:
            return ""

    # Prefer an existing blank tab as the survivor; otherwise keep the first
    # and blank it out so no ad JS keeps running in it.
    keep = next((t for t in tabs if _url(t).startswith("about:blank")), tabs[0])
    closed = 0
    for t in tabs:
        if t is keep:
            continue
        with suppress(Exception):
            await asyncio.wait_for(t.close(), timeout=_CLOSE_TIMEOUT_S)
            closed += 1
    if not _url(keep).startswith("about:blank"):
        with suppress(Exception):
            await asyncio.wait_for(keep.get("about:blank"), timeout=_PROBE_TIMEOUT_S)
    if closed:
        log.info("nodriver_pool_stray_tabs_closed", count=closed)
    return closed


async def _reaper_loop() -> None:
    """Stop the pooled browser once it has been idle past the threshold."""
    global _browser
    while True:
        await asyncio.sleep(_REAPER_INTERVAL_S)
        if _browser is None:
            continue
        idle = time.monotonic() - _last_used
        if idle < _IDLE_SHUTDOWN_S:
            continue
        # Take the pool lock so we never kill a browser mid-extraction.
        async with _lock:
            if _browser is None:
                continue
            if time.monotonic() - _last_used < _IDLE_SHUTDOWN_S:
                continue  # a lease landed while we waited for the lock
            log.info("nodriver_pool_idle_shutdown", idle_s=round(idle, 1))
            await _hard_stop(_browser)
            _browser = None


def _ensure_reaper() -> None:
    global _reaper_task
    if _reaper_task is not None and not _reaper_task.done():
        return
    with suppress(RuntimeError):  # no running loop (import-time / tests)
        _reaper_task = asyncio.create_task(_reaper_loop())


async def _liveness_check(browser: Any) -> bool:
    """Real round-trip probe: open + close a throwaway tab.

    The old probe (`browser.tabs`) just touched an attribute — passed
    even after Chromium's WebSocket died, because the Python-side
    `Browser` object still held cached state. Result: dead browsers
    silently kept being handed out, every subsequent extraction hit
    `no close frame received or sent`. This actually talks to CDP, so
    a dead WS surfaces immediately."""
    try:
        tab = await asyncio.wait_for(
            browser.get("about:blank", new_tab=True), timeout=_PROBE_TIMEOUT_S
        )
        await asyncio.wait_for(tab.close(), timeout=_PROBE_TIMEOUT_S)
        return True
    except Exception:
        return False


async def _hard_stop(browser: Any) -> None:
    """Kill the browser process + suppress every exception. Used when
    we detect a dead browser and need to fully clear it before
    relaunch. Without timeout, `.stop()` can hang on a wedged process."""
    with suppress(Exception):
        await asyncio.wait_for(browser.stop(), timeout=_CLOSE_TIMEOUT_S)


async def _ensure_browser() -> Any:
    global _browser
    # Lazy-import so a missing nodriver doesn't break backend import
    # when the feature flag is off.
    import nodriver as uc

    if _browser is not None:
        if await _liveness_check(_browser):
            return _browser
        log.warning("nodriver_pool_browser_dead_recreating")
        await _hard_stop(_browser)
        _browser = None

    log.info("nodriver_pool_launching")
    _browser = await asyncio.wait_for(
        uc.start(
            headless=False,  # headless triggers nearly every bot detector
            browser_args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=DialMediaRouteProvider,Translate,AcceptCHFrame,PushMessaging",
                "--disable-notifications",
                # Window offscreen + small — invisible to the user but
                # still rendered (headless=False but visually hidden).
                "--window-position=-2000,-2000",
                "--window-size=1280,720",
                # Hard-block every popup at the browser level: window.open()
                # fails and target=_blank never creates a tab. The patchright
                # pool already neuters window.open via an init script, but
                # this pool had NO popup suppression at all — so ad frames on
                # the embed pages spawned real Chromium windows the user saw,
                # and every survivor kept spawning more.
                #
                # Safe because we capture the stream from NETWORK traffic on
                # the extraction tab; no provider flow depends on a popup.
                "--block-new-web-contents",
            ],
        ),
        timeout=30.0,
    )
    _touch()
    _ensure_reaper()
    log.info("nodriver_pool_ready", idle_shutdown_s=_IDLE_SHUTDOWN_S)
    return _browser


@asynccontextmanager
async def lease_tab() -> AsyncIterator[Any]:
    """Acquire a fresh tab for one extraction.

    Robustness:
      - `_ensure_browser` does a real CDP round-trip — dead browsers
        get killed + relaunched transparently.
      - If `new_tab` STILL fails (browser was alive when probed, then
        died between probe and use — rare race), we kill the browser
        and retry ONCE with a fresh launch.
      - `tab.close()` is timeout-wrapped so a wedged Chromium can't
        leak the pool lock — even if the close hangs, the lock gets
        released and the next request gets a fresh tab via the
        liveness check above.
    """
    global _browser
    async with _lock:
        browser = await _ensure_browser()
        try:
            tab = await asyncio.wait_for(
                browser.get("about:blank", new_tab=True), timeout=_PROBE_TIMEOUT_S
            )
        except Exception as e:
            # Browser died between liveness probe and use. Hard-stop
            # + relaunch + retry exactly once.
            log.warning("nodriver_pool_tab_open_failed_recreating", error=str(e))
            await _hard_stop(browser)
            _browser = None
            browser = await _ensure_browser()
            tab = await asyncio.wait_for(
                browser.get("about:blank", new_tab=True), timeout=_PROBE_TIMEOUT_S
            )
        _touch()
        try:
            yield tab
        finally:
            # Hard timeout on close — a wedged tab must NOT leak the
            # pool lock. If close hangs, we let the lock release; the
            # next lease's liveness check will catch the bad browser
            # and recreate it.
            try:
                await asyncio.wait_for(tab.close(), timeout=_CLOSE_TIMEOUT_S)
            except Exception as e:
                log.warning("nodriver_pool_tab_close_timeout", error=str(e))
            # Closing OUR tab is not enough — ad popups spawned during the
            # extraction are separate tabs the lease never tracked. Sweep
            # them here, while we still hold the lock, so nothing ad-driven
            # outlives the extraction that created it.
            with suppress(Exception):
                await _sweep_stray_tabs(browser)
            # Mark idle from the END of the lease, not the start, so a long
            # extraction can't be reaped the moment it finishes.
            _touch()


async def shutdown() -> None:
    """Called from lifespan on app shutdown."""
    global _browser, _reaper_task
    if _reaper_task is not None:
        _reaper_task.cancel()
        with suppress(Exception, asyncio.CancelledError):
            await _reaper_task
        _reaper_task = None
    if _browser is not None:
        with suppress(Exception):
            await _browser.stop()
        _browser = None


# Convenience helper — many call-sites just want to navigate + return
# the page's final HTML, no event listeners. Encapsulates that pattern.
async def fetch_html(
    url: str, *, settle_s: float = 2.0, timeout_s: float = 30.0
) -> str | None:
    """Navigate to `url` in a stealth tab, wait `settle_s` for JS
    settling, return the rendered HTML. Returns None on nav failure."""
    try:
        async with lease_tab() as tab:
            await asyncio.wait_for(tab.get(url), timeout=timeout_s)
            await asyncio.sleep(settle_s)
            html: str = await tab.get_content()
            return html
    except Exception as e:
        log.warning("nodriver_fetch_html_failed", url=url[:140], error=str(e))
        return None
