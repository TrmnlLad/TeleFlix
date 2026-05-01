"""Patchright browser lifecycle for the VidFast extractor.

Holds a single persistent Chromium context. Concurrency is serialized via an asyncio.Lock —
the player's button-click flow is timing-sensitive and racing tabs is flakier than waiting
in line.

If the context dies (browser crash, OS killed it, etc.), the next lease() call recreates it.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from app.config import get_settings
from app.logging_config import get_logger

log = get_logger(__name__)

_lock = asyncio.Lock()
_pw: Any | None = None
_context: Any | None = None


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
            asyncio.create_task(_check_and_close())

    _context.on("page", _on_new_page)
    log.info("browser_pool_ready")
    return _context


@asynccontextmanager
async def lease_page() -> AsyncIterator[Any]:
    """Acquire a Playwright Page exclusively for one extraction. The page is closed when
    the context manager exits — we always start fresh per extraction to avoid bleeding
    state from a previous run (URL, video element, console listeners)."""
    async with _lock:
        ctx = await _ensure_context()
        page = await ctx.new_page()
        try:
            yield page
        finally:
            with suppress(Exception):
                await page.close()


@asynccontextmanager
async def lease_context() -> AsyncIterator[Any]:
    """Lease the persistent context for parallel page work within a single extraction.

    The caller creates and closes its own pages inside the lease — useful when one
    extraction needs to run multiple page operations concurrently (multi-server
    extractor opens N tabs in parallel). Per-extraction the lock is held, so two
    different /resolve calls still serialize at the context level."""
    async with _lock:
        ctx = await _ensure_context()
        yield ctx


async def shutdown() -> None:
    """Called from FastAPI lifespan on app shutdown."""
    global _pw, _context
    with suppress(Exception):
        if _context is not None:
            await _context.close()
    with suppress(Exception):
        if _pw is not None:
            await _pw.stop()
    _context = None
    _pw = None
