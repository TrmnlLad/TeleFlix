"""Patchright browser lifecycle for the VidFast extractor.

Holds a single persistent Chromium context. Concurrency is serialized via an asyncio.Lock —
the player's button-click flow is timing-sensitive and racing tabs is flakier than waiting
in line.

If the context dies (browser crash, OS killed it, etc.), the next lease() call recreates it.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from app.config import get_settings
from app.logging_config import get_logger

log = get_logger(__name__)

_lock = asyncio.Lock()
_pw: Any | None = None
_context: Any | None = None

# See browser_pool_nodriver for the rationale — same idle-reaping policy so
# neither pool can sit on a windowed Chromium (~6 renderers) indefinitely.
_IDLE_SHUTDOWN_S = float(os.environ.get("TELEFLIX_BROWSER_IDLE_S", "180"))
_REAPER_INTERVAL_S = 30.0

_last_used: float = 0.0
_reaper_task: asyncio.Task[None] | None = None
# Strong refs to in-flight popup-closer tasks so they aren't GC'd mid-run.
_popup_tasks: set[asyncio.Task[None]] = set()


def _touch() -> None:
    global _last_used
    _last_used = time.monotonic()


async def _sweep_stray_pages(ctx: Any) -> int:
    """Close every page except one blank keep-alive. Returns count closed.

    Backstop for the `_on_new_page` auto-closer below, which can only act on
    popups that expose an `opener()`. Ad frames that use `noopener`, or that
    open a popup which itself opens another, slip past it — and once the
    leased page closed, those orphans stayed open in the persistent context
    forever, still running ad JS and still spawning more windows.

    Runs AFTER the extraction completes (lock held), so it cannot interfere
    with multi-tab extractors that legitimately create pages mid-lease.
    """
    try:
        pages = list(ctx.pages)
    except Exception:
        return 0
    if not pages:
        return 0

    def _url(p: Any) -> str:
        try:
            return (p.url or "").lower()
        except Exception:
            return ""

    keep = next((p for p in pages if _url(p).startswith("about:blank")), pages[0])
    closed = 0
    for p in pages:
        if p is keep:
            continue
        with suppress(Exception):
            await p.close()
            closed += 1
    if not _url(keep).startswith("about:blank"):
        with suppress(Exception):
            await keep.goto("about:blank")
    if closed:
        log.info("browser_pool_stray_pages_closed", count=closed)
    return closed


async def _reaper_loop() -> None:
    """Close the persistent context once idle past the threshold."""
    global _pw, _context
    while True:
        await asyncio.sleep(_REAPER_INTERVAL_S)
        if _context is None:
            continue
        idle = time.monotonic() - _last_used
        if idle < _IDLE_SHUTDOWN_S:
            continue
        async with _lock:
            if _context is None:
                continue
            if time.monotonic() - _last_used < _IDLE_SHUTDOWN_S:
                continue  # a lease landed while we waited for the lock
            log.info("browser_pool_idle_shutdown", idle_s=round(idle, 1))
            with suppress(Exception):
                await _context.close()
            with suppress(Exception):
                if _pw is not None:
                    await _pw.stop()
            _context = None
            _pw = None


def _ensure_reaper() -> None:
    global _reaper_task
    if _reaper_task is not None and not _reaper_task.done():
        return
    with suppress(RuntimeError):  # no running loop (import-time / tests)
        _reaper_task = asyncio.create_task(_reaper_loop())


async def _ensure_context() -> Any:
    global _pw, _context
    # Lazy-import patchright so the module loads cleanly even if extraction is disabled.
    from patchright.async_api import async_playwright

    if _context is not None:
        try:
            # Liveness probe: open a throwaway page. Accessing `.pages` doesn't raise
            # when the underlying browser has died externally (e.g., user closed the
            # window) — but `new_page()` does.
            test_page = await _context.new_page()
            await test_page.close()
            return _context
        except Exception as e:
            log.warning("browser_pool_context_dead_recreating", error=str(e))
            _context = None
            with suppress(Exception):
                if _pw is not None:
                    await _pw.stop()
            _pw = None

    settings = get_settings()
    profile_dir = (
        settings.patchright_profile_dir
        or os.path.join(os.environ.get("TMPDIR", "/tmp"), "teleflix-patchright-profile")
    )
    os.makedirs(profile_dir, exist_ok=True)

    log.info("browser_pool_launching", profile_dir=profile_dir)
    _pw = await async_playwright().start()
    _context = await _pw.chromium.launch_persistent_context(
        user_data_dir=profile_dir,
        channel="chrome",
        # 2026-04-27: tried headless, Cloudflare blocked us with a challenge page even
        # under patchright stealth. Sticking with windowed until we have a verified headless
        # bypass.
        headless=False,
        no_viewport=True,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            # Render the (non-headless, Cloudflare-passing) window OFF-SCREEN so
            # extraction is invisible to anyone at the machine. This is what turns
            # the extractor from "a Chrome window pops up playing the movie and
            # flails through ad popups" into silent background work. Position it
            # far off any display; keep a real size so the player still lays out
            # and fires its m3u8.
            "--window-position=-3200,-3200",
            "--window-size=1280,800",
            # An off-screen window reads as occluded/background to Chrome, which
            # then throttles rAF + timers — and the player needs live timers to
            # reach the m3u8 request. Disable every backgrounding heuristic so the
            # off-screen tab runs at full speed.
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
        ],
    )

    # Auto-close ad popups during extraction.
    #
    # VidFast's ad slots call window.open() and have <a target="_blank">
    # links that spawn new tabs mid-extraction. Those tabs steal focus,
    # slow the browser, and on a slow network the main extraction page's
    # m3u8 capture window can expire while Chromium is busy loading the
    # popup. Auto-closing them keeps the extraction deterministic.
    #
    # The "page" event fires for ALL pages created on the context,
    # including ones we make ourselves via `context.new_page()`. Use
    # `page.opener()` to discriminate: popups have an opener (the page
    # that triggered them), pages we created via the API have no opener
    # and are left alone.
    def _on_new_page(p: Any) -> None:
        async def _check_and_close() -> None:
            try:
                opener = await p.opener()
            except Exception:
                return
            if opener is None:
                return
            url = ""
            with suppress(Exception):
                url = p.url
            log.info("extractor_popup_closed", url=url)
            with suppress(Exception):
                await p.close()
        with suppress(RuntimeError):
            # Hold a strong reference until done — a bare create_task can be
            # GC'd mid-flight, which would let an ad popup survive the close.
            task = asyncio.create_task(_check_and_close())
            _popup_tasks.add(task)
            task.add_done_callback(_popup_tasks.discard)

    _context.on("page", _on_new_page)

    # Disarm ad popups BEFORE they paint. doo.lat (cuevana's movie
    # wrapper) calls `window.open(adUrl)` and uses `<a target="_blank">`
    # clicks during its bootstrap; both pop a visible window flash
    # before our `_on_new_page` auto-closer can catch them. Replacing
    # the open() call site with a no-op and stripping `target="_blank"`
    # on every page load suppresses the flash entirely while leaving
    # the captured-from-network m3u8 unaffected.
    with suppress(Exception):
        await _context.add_init_script(
            """
            (() => {
              try {
                Object.defineProperty(window, 'open',
                  { value: () => null, configurable: false, writable: false });
              }
              catch (e) { window.open = () => null; }
              // Neutralize anchor target=_blank → same-frame nav (harmless,
              // we capture from network not navigation).
              document.addEventListener('click', (e) => {
                const a = e.target && e.target.closest && e.target.closest('a[target]');
                if (a && a.target && a.target !== '_self') a.target = '_self';
              }, true);
            })();
            """
        )

    _touch()
    _ensure_reaper()
    log.info("browser_pool_ready", idle_shutdown_s=_IDLE_SHUTDOWN_S)
    return _context


@asynccontextmanager
async def lease_page() -> AsyncIterator[Any]:
    """Acquire a Playwright Page exclusively for one extraction. The page is closed when
    the context manager exits — we always start fresh per extraction to avoid bleeding
    state from a previous run (URL, video element, console listeners)."""
    async with _lock:
        ctx = await _ensure_context()
        page = await ctx.new_page()
        _touch()
        try:
            yield page
        finally:
            with suppress(Exception):
                await page.close()
            # Orphaned ad popups outlive `page` — sweep them while we still
            # hold the lock so nothing ad-driven survives this extraction.
            with suppress(Exception):
                await _sweep_stray_pages(ctx)
            _touch()


@asynccontextmanager
async def lease_context() -> AsyncIterator[Any]:
    """Lease the persistent context for parallel page work within a single extraction.

    The caller creates and closes its own pages inside the lease — useful when one
    extraction needs to run multiple page operations concurrently (multi-server
    extractor opens N tabs in parallel). Per-extraction the lock is held, so two
    different /resolve calls still serialize at the context level."""
    async with _lock:
        ctx = await _ensure_context()
        _touch()
        try:
            yield ctx
        finally:
            # Multi-tab extractors close their own pages, but ad popups they
            # provoked are not theirs to know about. Same sweep as lease_page.
            with suppress(Exception):
                await _sweep_stray_pages(ctx)
            _touch()


async def shutdown() -> None:
    """Called from FastAPI lifespan on app shutdown."""
    global _pw, _context, _reaper_task
    if _reaper_task is not None:
        _reaper_task.cancel()
        with suppress(Exception, asyncio.CancelledError):
            await _reaper_task
        _reaper_task = None
    with suppress(Exception):
        if _context is not None:
            await _context.close()
    with suppress(Exception):
        if _pw is not None:
            await _pw.stop()
    _context = None
    _pw = None
