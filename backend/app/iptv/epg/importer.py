"""End-to-end XMLTV import orchestrator (§5.6.3).

Owns: file open → SHA-256 dedup → streaming parse → batched SQLite upsert →
match-rebuild → imports row. Caller invokes via ``import_file(path)`` from
both the watcher and the upload endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.iptv.client import get_xtream
from app.iptv.epg import store
from app.iptv.epg.matcher import rebuild_match_sync
from app.iptv.epg.parser import iter_channels_and_programmes, open_xmltv
from app.logging_config import get_logger

log = get_logger(__name__)

_BATCH_SIZE = 5000


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def import_file(path: Path, *, force: bool = False) -> dict[str, Any]:
    """Parse + upsert + match-rebuild. Returns import summary.

    If the file's sha256 matches a prior import and ``force`` is False, returns
    the cached summary without re-parsing.
    """
    if not path.exists():
        raise FileNotFoundError(path)

    settings = get_settings()
    source_file = str(path)
    sha = _sha256_of(path)

    # SHA dedup
    if not force:
        with store.connect(readonly=True) as conn:
            prior = store.existing_import_sha(conn, source_file)
        if prior == sha:
            log.info("epg_import_noop", source_file=source_file, reason="unchanged_sha")
            with store.connect(readonly=True) as conn:
                row = conn.execute(
                    "SELECT * FROM imports WHERE source_file = ?", (source_file,)
                ).fetchone()
            return dict(row) if row else {"source_file": source_file, "ok": True, "skipped": True}

    log.info("epg_import_start", source_file=source_file, sha=sha[:12])
    t0 = time.perf_counter()

    # Streaming parse + batched insert. Run blocking IO/SQLite in a thread so the
    # FastAPI event loop stays responsive (the watcher polls every 60s; the upload
    # endpoint is sync-await-friendly).
    channels_added = 0
    programs_added = 0
    parse_errors = 0
    file_mtime = int(path.stat().st_mtime)
    now = int(time.time())

    def _do_parse() -> tuple[int, int]:
        nonlocal parse_errors
        ca = 0
        pa = 0
        with store.connect() as conn:
            with open_xmltv(path) as stream:
                conn.execute("BEGIN")
                channel_buf: list[dict[str, Any]] = []
                program_buf: list[dict[str, Any]] = []
                try:
                    for kind, item in iter_channels_and_programmes(
                        stream, preferred_lang=settings.iptv_epg_preferred_lang
                    ):
                        if kind == "channel":
                            channel_buf.append(item)
                            ca += 1
                            if len(channel_buf) >= _BATCH_SIZE:
                                _flush_channels(conn, channel_buf, source_file, now)
                                channel_buf.clear()
                        else:  # programme
                            program_buf.append(item)
                            pa += 1
                            if len(program_buf) >= _BATCH_SIZE:
                                _flush_programmes(conn, program_buf, source_file)
                                program_buf.clear()
                                if pa % (_BATCH_SIZE * 2) == 0:
                                    log.info("epg_import_progress", channels=ca, programs=pa)
                    if channel_buf:
                        _flush_channels(conn, channel_buf, source_file, now)
                    if program_buf:
                        _flush_programmes(conn, program_buf, source_file)
                    conn.execute("COMMIT")
                except Exception:
                    parse_errors += 1
                    conn.execute("ROLLBACK")
                    raise
        return ca, pa

    try:
        channels_added, programs_added = await asyncio.to_thread(_do_parse)
    except Exception as e:
        parse_duration_ms = int((time.perf_counter() - t0) * 1000)
        log.exception("epg_import_failed", source_file=source_file, error=str(e))
        with store.connect() as conn:
            store.record_import(
                conn,
                source_file=source_file,
                imported_at=now,
                file_mtime=file_mtime,
                file_sha256=sha,
                channels_added=0,
                programs_added=0,
                parse_duration_ms=parse_duration_ms,
                ok=False,
            )
            conn.commit()
        return {
            "source_file": source_file,
            "ok": False,
            "error": str(e),
            "channels_added": 0,
            "programs_added": 0,
            "parse_duration_ms": parse_duration_ms,
        }

    parse_duration_ms = int((time.perf_counter() - t0) * 1000)
    log.info(
        "epg_import_parsed",
        source_file=source_file,
        channels_added=channels_added,
        programs_added=programs_added,
        parse_duration_ms=parse_duration_ms,
    )

    # Record the import row before match-rebuild — the rebuild is best-effort and
    # might take a minute or two on a cold cache. /iptv/epg/imports + /health
    # should reflect that data is queryable immediately.
    with store.connect() as conn:
        store.record_import(
            conn,
            source_file=source_file,
            imported_at=now,
            file_mtime=file_mtime,
            file_sha256=sha,
            channels_added=channels_added,
            programs_added=programs_added,
            parse_duration_ms=parse_duration_ms,
            ok=True,
        )
        conn.commit()

    # Match-rebuild — parallel over categories with a small concurrency cap so
    # we don't hammer upstream. Cached per /iptv/live's 30min TTL, so subsequent
    # rebuilds within that window are essentially free.
    match_counts: dict[str, int] = {}
    try:
        match_counts = await _rebuild_match_with_concurrency()
        log.info(
            "epg_match_rebuild_after_import",
            source_file=source_file,
            **match_counts,
        )
    except Exception as e:
        log.exception("epg_match_rebuild_failed", error=str(e))

    log.info("epg_import_complete", source_file=source_file)
    return {
        "source_file": source_file,
        "ok": True,
        "channels_added": channels_added,
        "programs_added": programs_added,
        "parse_duration_ms": parse_duration_ms,
        "match": match_counts,
    }


_MATCH_FETCH_CONCURRENCY = 6


async def _rebuild_match_with_concurrency() -> dict[str, int]:
    """Pull all live categories' channels in parallel (capped) → rebuild match."""
    xtream = get_xtream()
    cats = await xtream.live_categories()
    sem = asyncio.Semaphore(_MATCH_FETCH_CONCURRENCY)

    async def _fetch_one(cat_id: str) -> list:
        async with sem:
            try:
                return await xtream.live_streams(category_id=cat_id)
            except Exception as e:
                log.warning("epg_match_cat_fetch_failed", category_id=cat_id, error=str(e))
                return []

    results = await asyncio.gather(*(_fetch_one(c.category_id) for c in cats))
    channels: list = [ch for sub in results for ch in sub]
    with store.connect() as conn:
        counts = rebuild_match_sync(conn, channels)
        conn.commit()
    return counts


def _flush_channels(
    conn: Any, buf: list[dict[str, Any]], source_file: str, now: int
) -> None:
    for ch in buf:
        store.upsert_channel(
            conn,
            channel_id=ch["channel_id"],
            display_name=ch["display_name"],
            icon_url=ch["icon_url"],
            source_file=source_file,
            now=now,
        )
        for alias_norm, alias_raw in ch["aliases"]:
            store.upsert_alias(
                conn,
                channel_id=ch["channel_id"],
                alias_norm=alias_norm,
                alias_raw=alias_raw,
            )


def _flush_programmes(
    conn: Any, buf: list[dict[str, Any]], source_file: str
) -> None:
    for p in buf:
        p_with_src = {**p, "source_file": source_file}
        store.upsert_program(conn, p_with_src)
