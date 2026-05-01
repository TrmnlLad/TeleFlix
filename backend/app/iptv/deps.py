"""FastAPI dependencies for IPTV endpoints (Bigplans2 §4.4).

The ``require_profile`` dep reads the ``X-Teleflix-Profile`` header,
validates it against the configured profile catalogue, and returns the
profile id string. Slot-bound endpoints inject this so they can pass
``profile_id`` into ``slot.acquire``.

Backward compat: clients without the header (legacy single-TV setups
mid-upgrade) fall through to ``"default"`` so a 1-profile deployment
keeps working byte-for-byte.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Header, HTTPException, Query

from app.profiles import cache as profiles_cache


async def require_profile(
    x_teleflix_profile: Annotated[str | None, Header(alias="X-Teleflix-Profile")] = None,
    profile: Annotated[
        str | None,
        Query(
            description=(
                "Profile id alternative for clients that can't set request "
                "headers — e.g. hls.js / ExoPlayer fetching the m3u8 with "
                "their own internal HTTP loader, where the URL travels but "
                "the X-Teleflix-Profile header doesn't. Frontend bakes this "
                "into the player src URL so internal m3u8 refreshes carry "
                "the profile across with the URL itself."
            ),
        ),
    ] = None,
) -> str:
    """Read the profile id from header OR ?profile= query (header wins).
    Validate against the in-memory profile cache (Bigplans4-hydrated from
    the DB at startup + on every CRUD mutation). Backward-compat: a
    request with neither header nor query falls through to ``"default"``;
    if that profile id isn't configured, the slot acquire layer surfaces
    the orphan error.

    The query-param path is what fixes the "Tab2 preempts Tab1" symptom:
    hls.js refreshes the live m3u8 every ~6s on its own internal HTTP
    loader, which doesn't carry our X-Teleflix-Profile header. Encoding
    the profile in the URL itself means every refresh tells the backend
    which profile owns this session, so the strict-pinning slot manager
    leases the right account on every cycle.
    """
    chosen = x_teleflix_profile or profile
    if not chosen:
        return "default"
    valid_ids = {p.id for p in profiles_cache.list_all()}
    if chosen not in valid_ids:
        raise HTTPException(status_code=403, detail="unknown profile")
    return chosen
