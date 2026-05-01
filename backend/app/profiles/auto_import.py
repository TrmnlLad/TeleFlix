"""One-time IPTV_PROFILES env auto-import (Bigplans4 calibration).

Bigplans2 shipped IPTV_PROFILES JSON env. Bigplans4 makes the DB the
source of truth. This module bridges the two: on first boot after the
Bigplans4 deploy, if the DB is empty AND IPTV_PROFILES env is non-empty,
seed the DB from env. Subsequent boots no-op (DB is no longer empty).

If the operator forgets to remove ``IPTV_PROFILES`` from ``.env`` after
the import, log a deprecation warning at every boot — visible nudge to
clean up.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.logging_config import get_logger
from app.profiles.models import ProfileRow

log = get_logger(__name__)


async def auto_import_legacy_env(session: AsyncSession) -> int:
    """Seed the DB from IPTV_PROFILES env if the DB is empty. Returns
    the number of rows imported. Idempotent."""
    settings = get_settings()
    count = (await session.execute(select(func.count(ProfileRow.id)))).scalar_one()
    if count > 0:
        if settings.iptv_profiles.strip():
            log.warning(
                "profiles_legacy_env_deprecated_ignored",
                hint="Remove IPTV_PROFILES from .env — DB is now the source of truth.",
            )
        return 0
    if not settings.iptv_profiles.strip():
        return 0
    accounts = settings.accounts
    imported = 0
    for i, p in enumerate(settings.profiles):
        # Bigplans2 env profiles use `label`; DB uses `name`. Bigplans4
        # renames `pinned_account_id` → `account_id`. The semantic also
        # shifted: None now means "orphaned, needs reassignment" (not
        # "unpinned, lease via LRU"). Round-robin assign accounts when
        # the env profile was unpinned — preserves the user's effective
        # working setup (default → primary, bedroom → backup) without
        # requiring a curl PATCH after deploy. If they want different
        # bindings they edit via the wizard / picker.
        account_id = p.pinned_account_id
        if account_id is None and accounts:
            account_id = accounts[i % len(accounts)].id
        row = ProfileRow(
            id=p.id,
            name=p.label or p.id,
            account_id=account_id,
            avatar_color=p.avatar_color,
        )
        session.add(row)
        imported += 1
    await session.flush()
    log.info("profiles_legacy_env_imported", count=imported)
    return imported
