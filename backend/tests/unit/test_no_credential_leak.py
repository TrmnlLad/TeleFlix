"""Walk the repo and fail if the literal IPTV credential values appear in any
file outside `backend/.env`.

The repo isn't a git repo (per `teleflix` env), so we walk the filesystem and
exclude well-known generated/hidden directories. The credential VALUES come
from the environment via Settings — the test loads them dynamically, so we
never hardcode the secret here either.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.config import get_settings, reset_settings_cache

REPO_ROOT = Path(__file__).resolve().parents[3]

# Directories to skip — virtual envs, caches, build outputs, vendored deps,
# and the env file itself (where the credentials legitimately live).
EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        ".venv",
        "venv",
        "node_modules",
        ".cache",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".git",
        ".coverage",
        "htmlcov",
    }
)
EXCLUDED_FILE_NAMES: frozenset[str] = frozenset(
    {
        ".env",
    }
)
# Skip large generated / binary files that can't reasonably contain credentials.
SKIP_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".zip",
        ".gz",
        ".tar",
        ".bin",
        ".sqlite",
        ".sqlite-shm",
        ".sqlite-wal",
        ".db",
        ".lock",
    }
)
MAX_FILE_BYTES = 5 * 1024 * 1024  # skip anything > 5MB to keep the test fast


def _iter_repo_files() -> list[Path]:
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDED_DIRS]
        for name in filenames:
            if name in EXCLUDED_FILE_NAMES:
                continue
            path = Path(dirpath) / name
            if path.suffix.lower() in SKIP_EXTENSIONS:
                continue
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            out.append(path)
    return out


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="strict")
    except (UnicodeDecodeError, OSError):
        # Binary or unreadable — skip rather than fail the test on encoding noise.
        return None


@pytest.fixture
def secrets() -> list[str]:
    reset_settings_cache()
    s = get_settings()
    return [v for v in [s.iptv_username, s.iptv_password, s.iptv_epg_admin_secret] if v]


def test_credentials_do_not_leak(secrets: list[str]) -> None:
    if not secrets:
        pytest.skip(
            "No IPTV credentials configured in backend/.env — nothing to enforce."
        )

    offenders: list[tuple[Path, str]] = []
    for path in _iter_repo_files():
        text = _read_text(path)
        if text is None:
            continue
        for s in secrets:
            if s in text:
                offenders.append((path, s))
                break  # one finding per file is enough

    if offenders:
        rel = [
            f"  {path.relative_to(REPO_ROOT)}  (matched secret length={len(s)})"
            for path, s in offenders
        ]
        pytest.fail(
            "Credential leak detected — these files contain literal values from "
            "backend/.env. Move them to env-only references:\n" + "\n".join(rel)
        )
