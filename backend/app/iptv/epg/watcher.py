"""60s directory-poll task. Picks up XMLTV files dropped into
``iptv_epg_import_dir`` and runs them through importer.import_file.

SHA-dedup at the importer level means dropping the same file twice is a noop;
re-saving with new mtime + same content is also a noop.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.config import get_settings
from app.iptv.epg.importer import import_file
from app.logging_config import get_logger

log = get_logger(__name__)

_task: asyncio.Task[None] | None = None


def _import_dir() -> Path:
    settings = get_settings()
    if settings.iptv_epg_import_dir:
        return Path(settings.iptv_epg_import_dir)
    backend_root = Path(__file__).resolve().parents[3]
    return backend_root / ".cache" / "iptv-epg-imports"


async def _scan_once() -> None:
    d = _import_dir()
    d.mkdir(parents=True, exist_ok=True)
    for path in sorted(d.iterdir()):
        if not path.is_file():
            continue
        if path.suffix not in (".xml", ".gz") and path.suffixes[-2:] != [".xml", ".gz"]:
            continue
        try:
            await import_file(path)
        except Exception as e:
            log.warning("epg_watcher_import_error", path=str(path), error=str(e))


async def _loop() -> None:
    settings = get_settings()
    interval = max(5, settings.iptv_epg_watch_interval_s)
    log.info("epg_watcher_started", import_dir=str(_import_dir()), interval_s=interval)
    # Scan once on start so existing files get picked up before the first sleep.
    try:
        await _scan_once()
    except Exception as e:
        log.exception("epg_watcher_initial_scan_failed", error=str(e))
    while True:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return
        try:
            await _scan_once()
        except Exception as e:
            log.warning("epg_watcher_scan_error", error=str(e))


async def start() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(_loop(), name="iptv-epg-watcher")


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
