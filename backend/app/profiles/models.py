"""SQLAlchemy ORM mapping for the profiles table (Bigplans4 §3.1).

Wire-level Pydantic schemas live in ``schemas.py`` — DB layer and HTTP API
refactor independently. ``to_response`` is a method on the row, not a free
function, so the conversion stays attached to the row's column set.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

if TYPE_CHECKING:
    from app.profiles.schemas import ProfileResponse


def _now_unix() -> int:
    return int(datetime.now(UTC).timestamp())


class Base(DeclarativeBase):
    pass


class ProfileRow(Base):
    __tablename__ = "profiles"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    # NULL after env reconciliation evicts a stale binding — surfaces as
    # "Needs account" in the picker until the user re-assigns.
    account_id: Mapped[str | None] = mapped_column(String, nullable=True)
    avatar_color: Mapped[str] = mapped_column(String, nullable=False)
    preferred_height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False, default=_now_unix)
    last_used_at: Mapped[int] = mapped_column(Integer, nullable=False, default=_now_unix)

    __table_args__ = (UniqueConstraint("name", name="uq_profiles_name"),)

    def to_response(self) -> ProfileResponse:
        # Imported lazily to avoid a circular import at module load.
        from app.profiles.schemas import ProfileResponse

        return ProfileResponse(
            id=self.id,
            name=self.name,
            account_id=self.account_id,
            avatar_color=self.avatar_color,
            preferred_height=self.preferred_height,
            created_at=self.created_at,
            last_used_at=self.last_used_at,
        )
