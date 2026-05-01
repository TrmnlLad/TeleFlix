"""SQLite-backed EPG store (§5.6.1, §5.6.2).

Holds parsed XMLTV channels + programmes + aliases + materialized provider→EPG
match. Sub-millisecond lookups for "now playing" and the next-24h grid via the
compound index on (channel_id, start, stop).

We open a fresh connection per call (sqlite3 is process-local; no async). For
the household-scale concurrency we expect, that's fine; the indices keep query
times well under the FastAPI request budget.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.logging_config import get_logger

log = get_logger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
  channel_id   TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  icon_url     TEXT,
  source_file  TEXT,
  last_seen    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_aliases (
  channel_id   TEXT NOT NULL,
  alias_norm   TEXT NOT NULL,
  alias_raw    TEXT NOT NULL,
  PRIMARY KEY (channel_id, alias_norm),
  FOREIGN KEY (channel_id) REFERENCES channels(channel_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_alias_lookup ON channel_aliases(alias_norm);

CREATE TABLE IF NOT EXISTS channel_match (
  provider_stream_id INTEGER PRIMARY KEY,
  channel_id         TEXT    NOT NULL,
  match_method       TEXT    NOT NULL,
  matched_at         INTEGER NOT NULL,
  FOREIGN KEY (channel_id) REFERENCES channels(channel_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_channel_match_chid ON channel_match(channel_id);

CREATE TABLE IF NOT EXISTS programs (
  channel_id   TEXT    NOT NULL,
  start        INTEGER NOT NULL,
  stop         INTEGER NOT NULL,
  title        TEXT    NOT NULL,
  sub_title    TEXT,
  description  TEXT,
  category     TEXT,
  episode_num  TEXT,
  icon_url     TEXT,
  is_new       INTEGER NOT NULL DEFAULT 0,
  is_live      INTEGER NOT NULL DEFAULT 0,
  is_premiere  INTEGER NOT NULL DEFAULT 0,
  source_file  TEXT,
  PRIMARY KEY (channel_id, start)
);
CREATE INDEX IF NOT EXISTS idx_programs_channel_time ON programs(channel_id, start, stop);

CREATE TABLE IF NOT EXISTS imports (
  source_file       TEXT PRIMARY KEY,
  imported_at       INTEGER NOT NULL,
  file_mtime        INTEGER,
  file_sha256       TEXT,
  channels_added    INTEGER NOT NULL,
  programs_added    INTEGER NOT NULL,
  parse_duration_ms INTEGER NOT NULL,
  ok                INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

_init_lock = threading.Lock()
_initialized: set[str] = set()


def db_path() -> Path:
    settings = get_settings()
    if settings.iptv_epg_db_path:
        return Path(settings.iptv_epg_db_path)
    backend_root = Path(__file__).resolve().parents[3]
    return backend_root / ".cache" / "iptv-epg.sqlite"


def _init_if_needed(path: Path) -> None:
    key = str(path)
    if key in _initialized:
        return
    with _init_lock:
        if key in _initialized:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()
        _initialized.add(key)


@contextmanager
def connect(*, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    path = db_path()
    _init_if_needed(path)
    if readonly:
        # `mode=ro` URI; serves the lookup hot path without write contention.
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


# ---------- writes (used by importer + matcher) ----------


def upsert_channel(
    conn: sqlite3.Connection,
    *,
    channel_id: str,
    display_name: str,
    icon_url: str | None,
    source_file: str,
    now: int,
) -> None:
    conn.execute(
        """INSERT INTO channels(channel_id, display_name, icon_url, source_file, last_seen)
           VALUES(?, ?, ?, ?, ?)
           ON CONFLICT(channel_id) DO UPDATE SET
               display_name = excluded.display_name,
               icon_url = COALESCE(excluded.icon_url, channels.icon_url),
               source_file = excluded.source_file,
               last_seen = excluded.last_seen""",
        (channel_id, display_name, icon_url, source_file, now),
    )


def upsert_alias(
    conn: sqlite3.Connection,
    *,
    channel_id: str,
    alias_norm: str,
    alias_raw: str,
) -> None:
    if not alias_norm or len(alias_norm) < 2:
        return
    conn.execute(
        """INSERT OR IGNORE INTO channel_aliases(channel_id, alias_norm, alias_raw)
           VALUES(?, ?, ?)""",
        (channel_id, alias_norm, alias_raw),
    )


def upsert_program(conn: sqlite3.Connection, row: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO programs(channel_id, start, stop, title, sub_title, description,
                                category, episode_num, icon_url, is_new, is_live, is_premiere,
                                source_file)
           VALUES(:channel_id, :start, :stop, :title, :sub_title, :description,
                  :category, :episode_num, :icon_url, :is_new, :is_live, :is_premiere,
                  :source_file)
           ON CONFLICT(channel_id, start) DO UPDATE SET
               stop = excluded.stop,
               title = excluded.title,
               sub_title = excluded.sub_title,
               description = excluded.description,
               category = excluded.category,
               episode_num = excluded.episode_num,
               icon_url = excluded.icon_url,
               is_new = excluded.is_new,
               is_live = excluded.is_live,
               is_premiere = excluded.is_premiere,
               source_file = excluded.source_file""",
        row,
    )


def record_import(
    conn: sqlite3.Connection,
    *,
    source_file: str,
    imported_at: int,
    file_mtime: int | None,
    file_sha256: str,
    channels_added: int,
    programs_added: int,
    parse_duration_ms: int,
    ok: bool,
) -> None:
    conn.execute(
        """INSERT INTO imports(source_file, imported_at, file_mtime, file_sha256,
                               channels_added, programs_added, parse_duration_ms, ok)
           VALUES(?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(source_file) DO UPDATE SET
               imported_at = excluded.imported_at,
               file_mtime = excluded.file_mtime,
               file_sha256 = excluded.file_sha256,
               channels_added = excluded.channels_added,
               programs_added = excluded.programs_added,
               parse_duration_ms = excluded.parse_duration_ms,
               ok = excluded.ok""",
        (
            source_file,
            imported_at,
            file_mtime,
            file_sha256,
            channels_added,
            programs_added,
            parse_duration_ms,
            int(ok),
        ),
    )


def existing_import_sha(conn: sqlite3.Connection, source_file: str) -> str | None:
    row = conn.execute(
        "SELECT file_sha256 FROM imports WHERE source_file = ?", (source_file,)
    ).fetchone()
    return row[0] if row else None


def replace_channel_match(
    conn: sqlite3.Connection,
    rows: list[tuple[int, str, str]],  # (provider_stream_id, channel_id, match_method)
) -> None:
    """Atomically rebuild the entire channel_match table."""
    now = int(time.time())
    with conn:
        conn.execute("DELETE FROM channel_match")
        conn.executemany(
            "INSERT INTO channel_match(provider_stream_id, channel_id, match_method, matched_at) "
            "VALUES(?, ?, ?, ?)",
            [(sid, cid, method, now) for sid, cid, method in rows],
        )


# ---------- reads (used by api.py) ----------


def lookup_channel_id_for_stream(
    conn: sqlite3.Connection, stream_id: int
) -> str | None:
    row = conn.execute(
        "SELECT channel_id FROM channel_match WHERE provider_stream_id = ?",
        (stream_id,),
    ).fetchone()
    return row[0] if row else None


def now_playing(conn: sqlite3.Connection, channel_id: str, t: int) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT channel_id, start, stop, title, sub_title, description, category,
                  episode_num, icon_url, is_new, is_live, is_premiere
           FROM programs
           WHERE channel_id = ? AND start <= ? AND stop > ?
           ORDER BY start DESC LIMIT 1""",
        (channel_id, t, t),
    ).fetchone()
    return dict(row) if row else None


def now_next(
    conn: sqlite3.Connection, channel_id: str, t: int, limit: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT channel_id, start, stop, title, sub_title, description, category,
                  episode_num, icon_url, is_new, is_live, is_premiere
           FROM programs
           WHERE channel_id = ? AND stop > ?
           ORDER BY start LIMIT ?""",
        (channel_id, t, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def schedule(
    conn: sqlite3.Connection, channel_id: str, t_start: int, t_end: int
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT channel_id, start, stop, title, sub_title, description, category,
                  episode_num, icon_url, is_new, is_live, is_premiere
           FROM programs
           WHERE channel_id = ? AND start < ? AND stop > ?
           ORDER BY start""",
        (channel_id, t_end, t_start),
    ).fetchall()
    return [dict(r) for r in rows]


def health_summary(conn: sqlite3.Connection) -> dict[str, Any]:
    last = conn.execute(
        "SELECT MAX(imported_at) AS t FROM imports WHERE ok = 1"
    ).fetchone()
    last_imported_at = last["t"] if last and last["t"] else None
    chans = conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
    progs = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    matched = conn.execute("SELECT COUNT(*) FROM channel_match").fetchone()[0]
    return {
        "last_imported_at": last_imported_at,
        "channels": chans,
        "programs": progs,
        "matched_channels": matched,
    }


def list_imports(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT source_file, imported_at, channels_added, programs_added, "
        "parse_duration_ms, ok FROM imports ORDER BY imported_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def is_stale(last_imported_at: int | None) -> bool:
    if last_imported_at is None:
        return True
    settings = get_settings()
    return (int(time.time()) - last_imported_at) > settings.iptv_epg_stale_threshold_s
