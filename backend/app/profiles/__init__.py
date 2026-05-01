"""User-created local profile flow (Bigplans4).

Persists per-user profile rows in an SQLite database via SQLAlchemy 2.0
async + Alembic migrations. Slot manager (Bigplans2) reads the in-memory
``cache`` snapshot, which is hydrated from the DB at startup and refreshed
on every CRUD mutation.

See ``docs/Bigplans4.md`` and ``docs/Bigplans4-execution.md``.
"""
