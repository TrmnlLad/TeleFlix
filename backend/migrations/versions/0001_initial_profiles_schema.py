"""initial profiles schema

Revision ID: 0001
Revises:
Create Date: 2026-04-30

Bigplans4 §3.1 — profiles table + UNIQUE on name + last_used_at desc index
for picker most-recently-used ordering.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "profiles",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=True),
        sa.Column("avatar_color", sa.String(), nullable=False),
        sa.Column("preferred_height", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("last_used_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="uq_profiles_name"),
    )
    op.create_index(
        "ix_profiles_last_used_at_desc",
        "profiles",
        [sa.text("last_used_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_profiles_last_used_at_desc", table_name="profiles")
    op.drop_table("profiles")
