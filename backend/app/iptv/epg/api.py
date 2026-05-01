"""EPG lookup + admin endpoints (§5.6.6).

Read endpoints (now / now-next / schedule) return ``{stale: bool, data: ...}``
envelope; the staleness signal lives in the typed schema, not headers, so the
frontend's ``useEpgNowNext`` hook can unwrap consistently.

Admin endpoints (POST /import, POST /reimport, DELETE /imports/{source}) are
gated behind a shared-secret header (``X-TeleFlix-Admin``) until real auth ships.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.iptv.epg import store
from app.iptv.epg.importer import import_file
from app.iptv.epg.watcher import _import_dir
from app.logging_config import get_logger

router = APIRouter(prefix="/iptv/epg", tags=["iptv"])
log = get_logger(__name__)


# ---------- response models ----------


class Program(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channel_id: str
    start: int
    stop: int
    title: str
    sub_title: str | None = None
    description: str | None = None
    category: str | None = None
    episode_num: str | None = None
    icon_url: str | None = None
    is_new: int = 0
    is_live: int = 0
    is_premiere: int = 0


class NowEnvelope(BaseModel):
    stale: bool
    data: Program | None


class ListEnvelope(BaseModel):
    stale: bool
    data: list[Program] = Field(default_factory=list)


class ImportRow(BaseModel):
    source_file: str
    imported_at: int
    channels_added: int
    programs_added: int
    parse_duration_ms: int
    ok: int


class EpgHealthResponse(BaseModel):
    last_imported_at: int | None
    channels: int
    programs: int
    matched_channels: int
    stale: bool


class ImportSummary(BaseModel):
    source_file: str
    ok: bool
    channels_added: int = 0
    programs_added: int = 0
    parse_duration_ms: int = 0
    skipped: bool | None = None
    error: str | None = None
    match: dict[str, int] | None = None


# ---------- helpers ----------


def _check_admin(secret: str | None) -> None:
    settings = get_settings()
    expected = settings.iptv_epg_admin_secret
    if not expected:
        raise HTTPException(
            status_code=403,
            detail="Admin endpoints are disabled — set IPTV_EPG_ADMIN_SECRET in env to enable.",
        )
    if secret != expected:
        raise HTTPException(status_code=403, detail="bad admin secret")


def _resolve_for_stream(stream_id: int) -> tuple[str | None, bool]:
    """Returns (channel_id, stale)."""
    with store.connect(readonly=True) as conn:
        cid = store.lookup_channel_id_for_stream(conn, stream_id)
        summary = store.health_summary(conn)
    return cid, store.is_stale(summary["last_imported_at"])


# ---------- read endpoints ----------


@router.get(
    "/now",
    operation_id="iptv_epg_now",
    response_model=NowEnvelope,
    summary="Now-playing programme on a live channel",
)
async def epg_now(stream_id: int = Query(..., ge=1)) -> NowEnvelope:
    cid, stale = _resolve_for_stream(stream_id)
    if not cid:
        return NowEnvelope(stale=stale, data=None)
    with store.connect(readonly=True) as conn:
        row = store.now_playing(conn, cid, int(time.time()))
    return NowEnvelope(stale=stale, data=Program.model_validate(row) if row else None)


@router.get(
    "/now-next",
    operation_id="iptv_epg_now_next",
    response_model=ListEnvelope,
    summary="Now + next N programmes on a live channel",
)
async def epg_now_next(
    stream_id: int = Query(..., ge=1),
    limit: int = Query(4, ge=1, le=24),
) -> ListEnvelope:
    cid, stale = _resolve_for_stream(stream_id)
    if not cid:
        return ListEnvelope(stale=stale, data=[])
    with store.connect(readonly=True) as conn:
        rows = store.now_next(conn, cid, int(time.time()), limit)
    return ListEnvelope(stale=stale, data=[Program.model_validate(r) for r in rows])


@router.get(
    "/schedule",
    operation_id="iptv_epg_schedule",
    response_model=ListEnvelope,
    summary="Programmes within the next N hours on a live channel",
)
async def epg_schedule(
    stream_id: int = Query(..., ge=1),
    hours: int = Query(24, ge=1, le=168),
) -> ListEnvelope:
    cid, stale = _resolve_for_stream(stream_id)
    if not cid:
        return ListEnvelope(stale=stale, data=[])
    now = int(time.time())
    with store.connect(readonly=True) as conn:
        rows = store.schedule(conn, cid, now, now + hours * 3600)
    return ListEnvelope(stale=stale, data=[Program.model_validate(r) for r in rows])


@router.get(
    "/health",
    operation_id="iptv_epg_health",
    response_model=EpgHealthResponse,
    summary="EPG dataset summary",
)
async def epg_health() -> EpgHealthResponse:
    with store.connect(readonly=True) as conn:
        summary = store.health_summary(conn)
    summary["stale"] = store.is_stale(summary["last_imported_at"])
    return EpgHealthResponse.model_validate(summary)


@router.get(
    "/imports",
    operation_id="iptv_epg_imports",
    response_model=list[ImportRow],
    summary="List previous XMLTV imports",
)
async def epg_imports() -> list[ImportRow]:
    with store.connect(readonly=True) as conn:
        rows = store.list_imports(conn)
    return [ImportRow.model_validate(r) for r in rows]


# ---------- admin endpoints ----------


@router.post(
    "/import",
    operation_id="iptv_epg_import_upload",
    response_model=ImportSummary,
    summary="Upload an XMLTV file (multipart). Writes to import dir, parses synchronously.",
)
async def epg_import_upload(
    file: Annotated[UploadFile, File(...)],
    x_teleflix_admin: Annotated[str | None, Header(alias="X-TeleFlix-Admin")] = None,
) -> ImportSummary:
    _check_admin(x_teleflix_admin)
    target_dir = _import_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    # Honor the original filename if reasonable; sanitize to basename only.
    fname = Path(file.filename or "uploaded.xml").name
    if not (fname.endswith(".xml") or fname.endswith(".xml.gz") or fname.endswith(".gz")):
        fname += ".xml"
    target = target_dir / fname
    with target.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    summary = await import_file(target, force=True)
    return ImportSummary.model_validate(summary)


@router.post(
    "/reimport",
    operation_id="iptv_epg_reimport",
    response_model=ImportSummary,
    summary="Re-run import on an existing source file (force, ignores SHA cache)",
)
async def epg_reimport(
    source: Annotated[str, Query(...)],
    x_teleflix_admin: Annotated[str | None, Header(alias="X-TeleFlix-Admin")] = None,
) -> ImportSummary:
    _check_admin(x_teleflix_admin)
    path = Path(source)
    if not path.exists():
        raise HTTPException(status_code=404, detail="file not found")
    summary = await import_file(path, force=True)
    return ImportSummary.model_validate(summary)


@router.delete(
    "/imports/{source_file:path}",
    operation_id="iptv_epg_delete_import",
    response_model=dict[str, Any],
    summary="Remove an imported file's contributions (rare op; rebuilds match table)",
)
async def epg_delete_import(
    source_file: str,
    x_teleflix_admin: Annotated[str | None, Header(alias="X-TeleFlix-Admin")] = None,
) -> dict[str, Any]:
    _check_admin(x_teleflix_admin)
    with store.connect() as conn:
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM programs WHERE source_file = ?", (source_file,))
            # Don't delete channels/aliases — other imports may still reference them.
            conn.execute("DELETE FROM imports WHERE source_file = ?", (source_file,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    log.info("epg_import_deleted", source_file=source_file)
    return {"source_file": source_file, "deleted": True}
