"""Tests for the multi-account / profile env parsing in config.

Covers Bigplans2 §4.1 backward-compat fallback, JSON parsing, validation
errors, and the lookup helpers in app.iptv.accounts.
"""

from __future__ import annotations

import pytest

from app.config import Settings
from app.iptv.accounts import Account, Profile, find_account, find_profile


# ---------- legacy fallback ----------


def test_legacy_single_account_fallback_when_iptv_accounts_empty() -> None:
    s = Settings(iptv_username="legacy_user", iptv_password="legacy_pw")
    accounts = s.accounts
    assert len(accounts) == 1
    assert accounts[0].id == "default"
    assert accounts[0].username == "legacy_user"
    assert accounts[0].password == "legacy_pw"
    assert accounts[0].max_concurrent == 1


def test_legacy_single_profile_fallback_when_iptv_profiles_empty() -> None:
    s = Settings(iptv_username="u", iptv_password="p")
    profiles = s.profiles
    assert len(profiles) == 1
    assert profiles[0].id == "default"
    assert profiles[0].label == "Default"
    assert profiles[0].pinned_account_id is None


# ---------- JSON parsing happy paths ----------


def test_iptv_accounts_parses_full_pool() -> None:
    s = Settings(
        iptv_accounts='[{"id":"primary","username":"u1","password":"p1","label":"Premium 4K"},'
        '{"id":"backup","username":"u2","password":"p2","max_concurrent":2}]'
    )
    accounts = s.accounts
    assert len(accounts) == 2
    assert accounts[0].id == "primary"
    assert accounts[0].label == "Premium 4K"
    assert accounts[0].max_concurrent == 1
    assert accounts[1].id == "backup"
    assert accounts[1].label == "backup"  # default fills from id when label absent
    assert accounts[1].max_concurrent == 2


def test_iptv_profiles_parses_full_catalog() -> None:
    s = Settings(
        iptv_accounts='[{"id":"primary","username":"u1","password":"p1"}]',
        iptv_profiles='[{"id":"living-room","label":"Living Room","avatar_color":"red",'
        '"pinned_account_id":"primary"},'
        '{"id":"bedroom","label":"Bedroom","avatar_color":"blue"}]',
    )
    profiles = s.profiles
    assert len(profiles) == 2
    assert profiles[0].id == "living-room"
    assert profiles[0].pinned_account_id == "primary"
    assert profiles[1].pinned_account_id is None  # unpinned


# ---------- validation errors ----------


def test_iptv_accounts_rejects_invalid_json() -> None:
    s = Settings(iptv_accounts="not json")
    with pytest.raises(ValueError, match="not valid JSON"):
        _ = s.accounts


def test_iptv_accounts_rejects_non_list() -> None:
    s = Settings(iptv_accounts='{"id":"x","username":"u","password":"p"}')
    with pytest.raises(ValueError, match="must be a JSON list"):
        _ = s.accounts


def test_iptv_accounts_rejects_duplicate_ids() -> None:
    s = Settings(
        iptv_accounts='[{"id":"x","username":"u1","password":"p1"},'
        '{"id":"x","username":"u2","password":"p2"}]'
    )
    with pytest.raises(ValueError, match="duplicated"):
        _ = s.accounts


def test_iptv_accounts_rejects_missing_username() -> None:
    s = Settings(iptv_accounts='[{"id":"x","password":"p"}]')
    with pytest.raises(ValueError, match="username missing"):
        _ = s.accounts


def test_iptv_accounts_rejects_empty_password() -> None:
    s = Settings(iptv_accounts='[{"id":"x","username":"u","password":""}]')
    with pytest.raises(ValueError, match="password missing"):
        _ = s.accounts


def test_iptv_profiles_rejects_pinned_to_unknown_account() -> None:
    s = Settings(
        iptv_accounts='[{"id":"primary","username":"u","password":"p"}]',
        iptv_profiles='[{"id":"x","label":"X","avatar_color":"red",'
        '"pinned_account_id":"nonexistent"}]',
    )
    with pytest.raises(ValueError, match="references no account"):
        _ = s.profiles


def test_iptv_profiles_rejects_duplicate_ids() -> None:
    s = Settings(
        iptv_profiles='[{"id":"x","label":"A","avatar_color":"red"},'
        '{"id":"x","label":"B","avatar_color":"blue"}]'
    )
    with pytest.raises(ValueError, match="duplicated"):
        _ = s.profiles


def test_iptv_profiles_rejects_missing_avatar_color() -> None:
    s = Settings(iptv_profiles='[{"id":"x","label":"X"}]')
    with pytest.raises(ValueError, match="avatar_color missing"):
        _ = s.profiles


# ---------- lookup helpers ----------


def test_find_account_returns_match() -> None:
    accounts = [
        Account(id="a", username="u1", password="p1"),
        Account(id="b", username="u2", password="p2"),
    ]
    assert find_account(accounts, "b") is accounts[1]
    assert find_account(accounts, "missing") is None


def test_find_profile_returns_match() -> None:
    profiles = [
        Profile(id="living-room", label="Living Room", avatar_color="red"),
        Profile(id="bedroom", label="Bedroom", avatar_color="blue", pinned_account_id="a"),
    ]
    assert find_profile(profiles, "bedroom") is profiles[1]
    assert find_profile(profiles, "missing") is None
