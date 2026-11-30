"""FastAPI application factory."""

from __future__ import annotations

# CRITICAL: load .env into os.environ BEFORE any other app module imports.
# Pydantic-settings reads .env into its own Settings object, but lots of
# our newer code (cf_proxy, browser_pool_nodriver) checks os.environ
# directly. Without this, `TELEFLIX_CF_PROXY` and `TELEFLIX_USE_NODRIVER`
# silently default to "off" even when set in .env.
from dotenv import load_dotenv as _load_dotenv

_load_dotenv()

import asyncio  # noqa: E402
from collections.abc import AsyncIterator  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
from pathlib import Path  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

from app import __version__
from app.api import (
    cuevana,
    cuevana_stream_proxy,
    health,
    iptv,
    iptv_stream_proxy,
    repelisplus,
    resolve,
    stream_proxy,
)
from app.config import get_settings
from app.extractors import browser_pool
from app.http.client import close_clients
from app.iptv import client as iptv_client
from app.iptv import prober as iptv_prober
from app.iptv import slot as iptv_slot
from app.iptv.epg import api as iptv_epg_api
from app.iptv.epg import watcher as iptv_epg_watcher
from app.logging_config import configure_logging, get_logger
from app.middleware.error_handler import register_error_handlers
from app.middleware.rate_limit import register_rate_limit
from app.middleware.request_id import RequestIdMiddleware
from app.profiles import auto_import as profiles_auto_import
from app.profiles import cache as profiles_cache
from app.profiles import db as profiles_db
from app.profiles import reconciliation as profiles_reconciliation
from app.profiles import router as profiles_router


async def _run_profiles_migrations() -> None:
    """Run alembic upgrade head in a thread (sync alembic, async lifespan).

    Wrapped in try/except so a corrupted DB / lock contention / schema
    drift surfaces as a structured log line at startup. The exception
    re-raises so uvicorn fails-loud rather than serving against a
    half-migrated DB.
    """
    from alembic import command
    from alembic.config import Config

    log = get_logger(__name__)
    backend_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_root / "migrations"))
    t0 = asyncio.get_event_loop().time()
    log.info("profiles_migrations_starting", db_path=str(backend_root / ".cache" / "teleflix-profiles.sqlite"))
    try:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    except Exception:
        log.exception("profiles_migrations_failed")
        raise
    log.info(
        "profiles_migrations_complete",
        elapsed_s=round(asyncio.get_event_loop().time() - t0, 3),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    log = get_logger(__name__)
    log.info(
        "app_startup",
        environment=settings.environment,
        redis=bool(settings.use_redis),
        version=__version__,
    )
    # Profiles persistence runs unconditionally — the frontend's
    # <ProfileGate> calls /profiles on every cold-start regardless of
    # IPTV state, and a 404 from the gate would lock the user out of
    # the entire app (including the VidFast/VOD path that doesn't need
    # IPTV at all). Auto-import + cache hydrate are cheap and safe to
    # run when IPTV is disabled — settings.profiles falls back to a
    # synthetic "default" profile, which the auto-importer seeds into
    # the DB so the picker has something to show. Reconciliation IS
    # gated on iptv_enabled because nulling account_ids only makes
    # sense when env actually defines the live account set; with IPTV
    # off we'd nuke perfectly valid pinnings.
    await profiles_db.init_engine()
    await _run_profiles_migrations()
    async with profiles_db.session_factory()() as session:
        await profiles_auto_import.auto_import_legacy_env(session)
        if settings.iptv_enabled:
            await profiles_reconciliation.reconcile_accounts(session)
        row_count = await profiles_cache.refresh_from_db(session)
        await session.commit()
        log.info("profiles_cache_hydrated", count=row_count)

    if settings.iptv_enabled:
        await iptv_slot.start_reaper()
        await iptv_epg_watcher.start()

    # Reap extractor Chromiums stranded by a previous run. The lifespan
    # shutdown below closes them on a clean stop, but this backend is
    # normally redeployed with `launchctl kickstart -k` (SIGKILL), and a
    # crash has the same effect — each orphan keeps ~6 renderers alive AND
    # keeps running ad JS that spawns visible popup windows. Matching is
    # restricted to our own temp profile dirs; see browser_reaper docstring.
    from app.extractors import browser_reaper

    browser_reaper.kill_orphans(reason="startup")

    if settings.transcode_enabled:
        from app.transcode.manager import get_manager

        await get_manager().start()

    try:
        yield
    finally:
        if settings.transcode_enabled:
            from app.transcode.manager import get_manager
            from app.transcode.remote import close_worker

            await get_manager().shutdown()
            await close_worker()
        await close_clients()
        await browser_pool.shutdown()
        # nodriver pool — only spun up when TELEFLIX_USE_NODRIVER=1.
        # The shutdown is a safe no-op when the pool was never started.
        from app.extractors import browser_pool_nodriver
        await browser_pool_nodriver.shutdown()
        # Backstop: if either pool's graceful close hung or the browser had
        # already been orphaned, make sure nothing of ours outlives us.
        browser_reaper.kill_orphans(reason="shutdown")
        await cuevana.close_client()
        await iptv_epg_watcher.stop()
        await iptv_slot.stop_reaper()
        await iptv_client.close_metadata_client()
        await iptv_stream_proxy.close_stream_clients()
        await iptv_prober.close_client()
        await profiles_db.shutdown_engine()
        log.info("app_shutdown")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="TeleFlix Scraper",
        description=(
            "Resolves a movie or series title (+ season/episode for TV) to an embeddable "
            "VidFast.pro URL. See docs/scraper-spec.md for the full contract."
        ),
        version=__version__,
        lifespan=lifespan,
        openapi_tags=[
            {"name": "resolve", "description": "Title → stream URL resolution."},
            {"name": "health", "description": "Liveness, readiness, version."},
            {"name": "iptv", "description": "IPTV (Live TV / VOD / Series / EPG) — Xtream provider."},
            {"name": "transcode", "description": "GPU Lab: live NVENC / CPU transcoding, telemetry, benchmark."},
        ],
    )

    # add_middleware PREPENDS, so the LAST add wins outermost. CORS must be
    # outermost — otherwise the rate-limit middleware's 429 short-circuit goes
    # back to the client without Access-Control-Allow-Origin and the WebView
    # logs `Access to fetch ... blocked by CORS policy`. Register order below
    # is therefore inner→outer: RequestId, rate-limit, then CORS last.
    app.add_middleware(RequestIdMiddleware)

    # Rate limiter mounts unconditionally — protects /profiles too, and
    # the per-resource bucket keys are inert when their target paths
    # aren't routed (no metering = no token consumed = no harm).
    register_rate_limit(app)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins_list,
        # OR'd with the list above. Covers every LAN origin the host can be
        # reached at (any RFC1918 address, *.local, loopback, any port) so a new
        # DHCP lease or a different Wi-Fi network doesn't require a config edit.
        # `or None` keeps Starlette's "no regex" path when the setting is blank.
        allow_origin_regex=settings.cors_allowed_origin_regex or None,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-Teleflix-Profile"],
        expose_headers=["X-Request-ID", "X-IPTV-Session", "X-Teleflix-Profile"],
        # Cache the preflight for 24h. Default Starlette is 600s; with
        # custom headers triggering preflight on every fresh-tab cold
        # cache, that's a measurable extra OPTIONS round-trip per minute
        # per session. 24h is the chrome-enforced upper cap.
        max_age=86_400,
    )

    # Outermost: public (tunnel) requests need the PIN cookie before anything
    # else runs. LAN requests pass straight through.
    from app.middleware.pin_gate import register_pin_gate

    register_pin_gate(app)

    register_error_handlers(app)

    app.include_router(resolve.router)
    app.include_router(health.router)
    app.include_router(stream_proxy.router)
    app.include_router(cuevana.router)
    app.include_router(cuevana_stream_proxy.router)
    app.include_router(repelisplus.router)
    # Profile + accounts routes mount unconditionally so the frontend
    # gate has a working /profiles endpoint regardless of IPTV state.
    # The wizard's account dropdown uses the legacy single-account
    # fallback when IPTV_ACCOUNTS is empty, so a 0-account state never
    # actually surfaces — settings.accounts always returns ≥1 entry.
    app.include_router(profiles_router.router)
    app.include_router(profiles_router.accounts_router)
    if settings.iptv_enabled:
        app.include_router(iptv.router)
        app.include_router(iptv_stream_proxy.router)
        app.include_router(iptv_epg_api.router)
    if settings.transcode_enabled:
        from app.transcode import router as transcode_router
        from app.transcode import telemetry

        telemetry.register_collector()
        app.include_router(transcode_router.router)
        app.include_router(telemetry.metrics_router)

    return app


app = create_app()
