"""Router integration tests — Bigplans4 §9.2 (9 tests).

Uses httpx.ASGITransport against the real router with an in-memory
SQLite DB injected via dependency override.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import reset_settings_cache
from app.profiles import cache as profiles_cache
from app.profiles import db as profiles_db
from app.profiles.models import Base


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IPTV_ENABLED", "true")
    monkeypatch.setenv("IPTV_HOSTS", "http://example.com")
    monkeypatch.setenv(
        "IPTV_ACCOUNTS",
        '[{"id":"primary","username":"u1","password":"p1","label":"Account A"},'
        '{"id":"backup","username":"u2","password":"p2","label":"Account B"}]',
    )
    reset_settings_cache()
    profiles_cache.clear_for_tests()


@pytest.fixture
async def app_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """FastAPI app + an in-memory profiles DB wired via dependency override."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    # Skip lifespan to avoid the real alembic + DB path; we wire the test
    # session via dependency_overrides instead.
    from app.main import app

    app.dependency_overrides[profiles_db.get_db] = _override_get_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.pop(profiles_db.get_db, None)
    await engine.dispose()


# ---------- list ----------


async def test_get_profiles_empty(app_client: httpx.AsyncClient) -> None:
    r = await app_client.get("/profiles")
    assert r.status_code == 200
    assert r.json() == []


# ---------- create ----------


async def test_post_profiles_creates(app_client: httpx.AsyncClient) -> None:
    r = await app_client.post(
        "/profiles",
        json={"name": "Living Room", "account_id": "primary", "avatar_color": "red"},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["name"] == "Living Room"
    assert body["account_id"] == "primary"
    assert body["avatar_color"] == "red"
    assert body["id"]
    assert body["preferred_height"] is None


async def test_post_profiles_unknown_account(app_client: httpx.AsyncClient) -> None:
    r = await app_client.post(
        "/profiles",
        json={"name": "Office", "account_id": "ghost", "avatar_color": "amber"},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "PROFILE_UNKNOWN_ACCOUNT"


async def test_get_profiles_after_create(app_client: httpx.AsyncClient) -> None:
    await app_client.post(
        "/profiles",
        json={"name": "Xyz", "account_id": "primary", "avatar_color": "red"},
    )
    r = await app_client.get("/profiles")
    assert r.status_code == 200
    assert len(r.json()) == 1


# ---------- update ----------


async def test_patch_profile_updates_field(app_client: httpx.AsyncClient) -> None:
    created = (
        await app_client.post(
            "/profiles",
            json={"name": "Den", "account_id": "primary", "avatar_color": "cyan"},
        )
    ).json()
    r = await app_client.patch(
        f"/profiles/{created['id']}", json={"avatar_color": "violet"}
    )
    assert r.status_code == 200
    assert r.json()["avatar_color"] == "violet"
    assert r.json()["name"] == "Den"


# ---------- delete ----------


async def test_delete_profile(app_client: httpx.AsyncClient) -> None:
    created = (
        await app_client.post(
            "/profiles",
            json={"name": "Toggle", "account_id": "primary", "avatar_color": "orange"},
        )
    ).json()
    r = await app_client.delete(f"/profiles/{created['id']}")
    assert r.status_code == 204
    follow = await app_client.patch(
        f"/profiles/{created['id']}", json={"avatar_color": "rose"}
    )
    assert follow.status_code == 404


# ---------- touch ----------


async def test_post_profile_touch(app_client: httpx.AsyncClient) -> None:
    created = (
        await app_client.post(
            "/profiles",
            json={"name": "Touchable", "account_id": "primary", "avatar_color": "red"},
        )
    ).json()
    r = await app_client.post(f"/profiles/{created['id']}/touch")
    assert r.status_code == 204


# ---------- accounts/public ----------


async def test_get_accounts_public_strips_credentials(
    app_client: httpx.AsyncClient,
) -> None:
    r = await app_client.get("/accounts/public")
    assert r.status_code == 200
    body = r.json()
    assert body == [
        {"id": "primary", "label": "Account A"},
        {"id": "backup", "label": "Account B"},
    ]
    # Defense-in-depth: no field besides id+label may slip through (would
    # indicate ProfileResponse vs PublicAccount confusion in the router).
    for entry in body:
        assert set(entry.keys()) == {"id", "label"}


# ---------- concurrent create race ----------


async def test_concurrent_create_same_name_one_wins(
    app_client: httpx.AsyncClient,
) -> None:
    payload = {"name": "Race", "account_id": "primary", "avatar_color": "red"}
    r1, r2 = await asyncio.gather(
        app_client.post("/profiles", json=payload),
        app_client.post("/profiles", json=payload),
    )
    statuses = sorted([r1.status_code, r2.status_code])
    # One 201, one 409 (PROFILE_NAME_TAKEN).
    assert statuses == [201, 409]
    losing = r1 if r1.status_code == 409 else r2
    assert losing.json()["error"]["code"] == "PROFILE_NAME_TAKEN"


# ---------- fresh install without IPTV ----------


async def test_first_profile_without_iptv_needs_no_account(
    app_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brand-new Docker install has Live TV off: the wizard gets no
    accounts to choose from and can still create the household's first
    profile with just a name and a colour."""
    from app.config import reset_settings_cache

    monkeypatch.setenv("IPTV_ENABLED", "false")
    reset_settings_cache()
    r = await app_client.get("/accounts/public")
    assert r.status_code == 200
    assert r.json() == []
    r = await app_client.post("/profiles", json={"name": "Hector", "avatar_color": "red"})
    assert r.status_code == 201
    assert r.json()["account_id"] is None
