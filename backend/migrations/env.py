"""Alembic env (Bigplans4 §4.6).

Async-aware. ``render_as_batch=True`` is non-negotiable for SQLite —
SQLite doesn't support ``ALTER TABLE`` for column changes; batch mode
emulates it by creating a new table, copying data, and renaming. Without
it, every column-type change at v2 onward would fail.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

from app.profiles.db import db_path
from app.profiles.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Force the URL to the live DB path (works for `alembic upgrade head` from
# the CLI as well as the in-process invocation from main.py lifespan).
config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{db_path()}")

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
