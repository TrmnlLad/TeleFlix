"""Multi-account / per-profile data model for the IPTV slot pool.

See ``docs/Bigplans2.md`` §3.1-3.2 for the full rationale. Quick model:

  Account  — one set of Xtream credentials. Pooled. Each account holds at
             most ``max_concurrent`` simultaneous live streams (almost
             always 1 for retail Xtream resellers).
  Profile  — one TV / household member identity. Pinned to an account
             when ``pinned_account_id`` is set; otherwise leases any idle
             account from the pool. Carries the avatar metadata the
             frontend renders in the picker.

Both are env-sourced for this PR (Bigplans2). A future Bigplans4 PR
swaps the *source* of profiles to a SQLite table without changing this
shape — anything reading ``Profile`` instances from this module keeps
working post-Bigplans4 because the dataclass interface is the contract.

Lookups go through ``settings.accounts`` / ``settings.profiles``
properties, which validate at parse time and raise on bad config so
deploys fail loud at startup instead of at first request.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Account:
    """One pooled Xtream credential set. ``max_concurrent`` defaults to 1
    because that's what every retail Xtream subscription enforces; a higher
    tier with multi-line support would set this explicitly in env JSON."""

    id: str
    username: str
    password: str
    label: str = ""
    max_concurrent: int = 1


@dataclass(frozen=True, slots=True)
class Profile:
    """One TV / household member identity.

    ``pinned_account_id`` is None for an unpinned profile (leases any idle
    account from the pool with LRU). When set, slot acquisitions for this
    profile MUST use that account — if it's busy on another profile, the
    acquire raises ``IPTVSlotBusy`` rather than preempting (strict pinning,
    per Bigplans2 §3.4 acquisition rule 3).
    """

    id: str
    label: str
    avatar_color: str
    pinned_account_id: str | None = None


def find_account(accounts: list[Account], account_id: str) -> Account | None:
    """O(N) lookup — N is at most a handful of accounts in practice."""
    for a in accounts:
        if a.id == account_id:
            return a
    return None


def find_profile(profiles: list[Profile], profile_id: str) -> Profile | None:
    """O(N) lookup — N is at most a handful of profiles in practice."""
    for p in profiles:
        if p.id == profile_id:
            return p
    return None
