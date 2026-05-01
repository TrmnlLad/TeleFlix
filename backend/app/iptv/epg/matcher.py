"""Cascade-match provider channels to imported XMLTV channels (§5.6.3 step 3).

Order: epg_channel_id exact → alias_exact (raw uppercase) → alias_bare (full
normalize). Builds the full channel_match table in one transaction so readers
never see partial state.
"""

from __future__ import annotations

import sqlite3

from app.iptv.client import get_xtream
from app.iptv.epg import store
from app.iptv.epg.normalize import bare_normalize
from app.logging_config import get_logger

log = get_logger(__name__)


async def rebuild_match() -> dict[str, int]:
    """Re-resolve every provider live channel against the channels/aliases tables.

    Returns counts by match_method.
    """
    # 1. Pull live channels (cache-friendly via existing /iptv/live caching, but
    # we call XtreamClient directly to skip the wrapper).
    xtream = get_xtream()
    cats = await xtream.live_categories()
    channels: list = []
    for c in cats:
        try:
            chans = await xtream.live_streams(category_id=c.category_id)
        except Exception as e:
            log.warning("epg_match_cat_fetch_failed", category_id=c.category_id, error=str(e))
            continue
        channels.extend(chans)

    # 2. Build alias indices in memory (one pass over channel_aliases / channels).
    rows: list[tuple[int, str, str]] = []
    counts = {"epg_id": 0, "alias_exact": 0, "alias_bare": 0, "skipped": 0}
    with store.connect() as conn:
        epg_ids = {r["channel_id"] for r in conn.execute("SELECT channel_id FROM channels")}
        alias_raw_to_cid: dict[str, str] = {}
        alias_norm_to_cid: dict[str, str] = {}
        for r in conn.execute("SELECT channel_id, alias_norm, alias_raw FROM channel_aliases"):
            alias_norm_to_cid.setdefault(r["alias_norm"], r["channel_id"])
            alias_raw_to_cid.setdefault(r["alias_raw"].strip().upper(), r["channel_id"])

        # 3. Resolve each provider channel.
        for ch in channels:
            sid = ch.stream_id
            epg_id = (ch.epg_channel_id or "").strip()
            if epg_id and epg_id in epg_ids:
                rows.append((sid, epg_id, "epg_id"))
                counts["epg_id"] += 1
                continue
            raw_upper = (ch.name or "").strip().upper()
            if raw_upper and raw_upper in alias_raw_to_cid:
                rows.append((sid, alias_raw_to_cid[raw_upper], "alias_exact"))
                counts["alias_exact"] += 1
                continue
            bare = bare_normalize(ch.name or "")
            if bare and bare in alias_norm_to_cid:
                rows.append((sid, alias_norm_to_cid[bare], "alias_bare"))
                counts["alias_bare"] += 1
                continue
            counts["skipped"] += 1

        # 4. Atomic swap — readers either see the OLD complete table or the NEW.
        store.replace_channel_match(conn, rows)

    log.info(
        "epg_match_rebuild_complete",
        total_provider=len(channels),
        matched=sum(counts[k] for k in ("epg_id", "alias_exact", "alias_bare")),
        **counts,
    )
    return counts


def rebuild_match_sync(conn: sqlite3.Connection, channels: list) -> dict[str, int]:
    """In-transaction variant — used by importer.py inside one writer connection.

    Same semantics as rebuild_match() but doesn't pull channels itself; caller
    provides them. Avoids a second round-trip when the importer is mid-flow.
    """
    rows: list[tuple[int, str, str]] = []
    counts = {"epg_id": 0, "alias_exact": 0, "alias_bare": 0, "skipped": 0}
    epg_ids = {r["channel_id"] for r in conn.execute("SELECT channel_id FROM channels")}
    alias_raw_to_cid: dict[str, str] = {}
    alias_norm_to_cid: dict[str, str] = {}
    for r in conn.execute("SELECT channel_id, alias_norm, alias_raw FROM channel_aliases"):
        alias_norm_to_cid.setdefault(r["alias_norm"], r["channel_id"])
        alias_raw_to_cid.setdefault(r["alias_raw"].strip().upper(), r["channel_id"])

    for ch in channels:
        sid = ch.stream_id
        epg_id = (ch.epg_channel_id or "").strip()
        if epg_id and epg_id in epg_ids:
            rows.append((sid, epg_id, "epg_id"))
            counts["epg_id"] += 1
            continue
        raw_upper = (ch.name or "").strip().upper()
        if raw_upper and raw_upper in alias_raw_to_cid:
            rows.append((sid, alias_raw_to_cid[raw_upper], "alias_exact"))
            counts["alias_exact"] += 1
            continue
        bare = bare_normalize(ch.name or "")
        if bare and bare in alias_norm_to_cid:
            rows.append((sid, alias_norm_to_cid[bare], "alias_bare"))
            counts["alias_bare"] += 1
            continue
        counts["skipped"] += 1

    store.replace_channel_match(conn, rows)
    return counts
