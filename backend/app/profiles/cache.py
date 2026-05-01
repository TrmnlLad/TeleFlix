"""In-memory profile snapshot cache (Bigplans4 §3.2).

Hydrated from the DB at startup and refreshed on every CRUD mutation.
Slot manager (Bigplans2) reads this cache on the hot acquire path
instead of round-tripping SQLite per request.

Thread-safe via a module-level lock — reads come from async request
handlers, writes happen from sync service callbacks. The lock keeps the
contract simple ("anything that mutates _cache holds the lock").

The ``Profile`` dataclass MOVED here from ``app/iptv/accounts.py`` as of
Bigplans4. ``Account`` stays in ``app/iptv/accounts.py`` because it's
env-sourced, not DB-sourced. Field rename: ``pinned_account_id`` →
``account_id``. The semantic shifted with the rename — see Bigplans4
execution doc.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.profiles.models import ProfileRow


@dataclass(frozen=True, slots=True)
class Profile:
    """In-memory snapshot of a ProfileRow.

    ``account_id`` is None when the profile is orphaned (operator removed
    the bound account from ``IPTV_ACCOUNTS`` env between deploys). Slot
    manager surfaces this as ``IPTVSlotBusy`` with a clear message, and
    the picker shows a "Needs account" badge.
    """

    id: str
    name: str
    account_id: str | None
    avatar_color: str
    preferred_height: int | None


_lock = Lock()
_cache: dict[str, Profile] = {}


def _row_to_profile(row: ProfileRow) -> Profile:
    return Profile(
        id=row.id,
        name=row.name,
        account_id=row.account_id,
        avatar_color=row.avatar_color,
        preferred_height=row.preferred_height,
    )


def get(profile_id: str) -> Profile | None:
    with _lock:
        return _cache.get(profile_id)


def list_all() -> list[Profile]:
    with _lock:
        return list(_cache.values())


def touch(row: ProfileRow) -> None:
    """Insert-or-update the cache from an ORM row. Called by the router
    after every successful CRUD mutation.
    """
    with _lock:
        _cache[row.id] = _row_to_profile(row)


def evict(profile_id: str) -> None:
    with _lock:
        _cache.pop(profile_id, None)


async def refresh_from_db(session: AsyncSession) -> int:
    """Rebuild the cache from a snapshot of every row. Returns the row
    count for logging. Called on lifespan startup (after migrations +
    reconciliation) and as a manual reset hook in tests.
    """
    result = await session.execute(select(ProfileRow))
    rows = list(result.scalars().all())
    with _lock:
        _cache.clear()
        for row in rows:
            _cache[row.id] = _row_to_profile(row)
    return len(rows)


def clear_for_tests() -> None:
    with _lock:
        _cache.clear()
