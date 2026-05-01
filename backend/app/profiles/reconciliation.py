"""Reconciliation: NULL out profile.account_id when the account no longer
exists in IPTV_ACCOUNTS env (Bigplans4 §4.8).

Runs once at lifespan startup, before the cache hydrates. The picker
surfaces nulled profiles with a "Needs account" badge.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.logging_config import get_logger
from app.profiles.models import ProfileRow

log = get_logger(__name__)


async def reconcile_accounts(session: AsyncSession) -> int:
    """Walk profiles; null any account_id no longer in env. Return the
    count of rows updated for the lifespan log line. Idempotent.
    """
    settings = get_settings()
    valid_ids = {a.id for a in settings.accounts}
    result = await session.execute(select(ProfileRow))
    nulled = 0
    for row in result.scalars().all():
        if row.account_id is not None and row.account_id not in valid_ids:
            log.warning(
                "profiles_account_orphaned",
                profile_id=row.id,
                profile_name=row.name,
                stale_account_id=row.account_id,
            )
            row.account_id = None
            nulled += 1
    if nulled:
        await session.flush()
    return nulled
