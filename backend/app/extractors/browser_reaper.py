"""Kill orphaned extractor Chromium processes.

The two browser pools (`browser_pool`, `browser_pool_nodriver`) close their
browsers from the FastAPI lifespan shutdown hook. That covers a clean stop —
but not a crash, a `kill -9`, or a `launchctl kickstart -k`, which is how this
backend is normally redeployed. Every one of those leaves a windowed Chromium
plus ~6 renderer processes running forever, and they accumulate across
restarts: observed 2026-07-22 with two full browsers still alive, several
renderers burning 38-80% CPU, long after any extraction had finished.

Those orphans are also the ones the user SEES — an abandoned ad tab keeps
executing `window.open()` on a timer, so Chromium windows keep appearing with
no extraction running at all.

SAFETY — the matching rule must never touch the user's own browser:

  * Our pools always launch with an explicit `--user-data-dir` pointing at a
    temp profile (`<TMPDIR>/teleflix-patchright-profile` for patchright,
    `<TMPDIR>/uc_XXXXXX` for nodriver, which randomizes the suffix per launch).
  * A normal desktop Chrome/Chromium started by the user has NO
    `--user-data-dir` flag at all — it uses the default profile location.

So we kill only processes whose command line contains `--user-data-dir=` with
one of our two markers. Anything else is left strictly alone. Verified on this
machine: the user's Chrome (pid 572) carries no such flag.
"""

from __future__ import annotations

import os
import signal
import subprocess

from app.logging_config import get_logger

log = get_logger(__name__)

# Profile-dir fragments that identify a browser WE launched.
_PATCHRIGHT_MARKER = "teleflix-patchright-profile"
_NODRIVER_PREFIX = "uc_"  # nodriver's temp profile: <TMPDIR>/uc_<random>


def _tmpdir() -> str:
    return (os.environ.get("TMPDIR") or "/tmp").rstrip("/")


def _is_ours(command: str) -> bool:
    """True only for a process launched with one of OUR temp profiles."""
    marker = "--user-data-dir="
    idx = command.find(marker)
    if idx < 0:
        return False
    # Take the profile path up to the next space (paths here are temp dirs
    # with no spaces; a quoted path with spaces simply won't match, which
    # fails safe toward NOT killing).
    path = command[idx + len(marker) :].split(" ", 1)[0]
    if _PATCHRIGHT_MARKER in path:
        return True
    base = os.path.basename(path)
    # Require the nodriver temp profile to actually live under TMPDIR so a
    # random unrelated "uc_"-prefixed dir elsewhere can't match.
    return base.startswith(_NODRIVER_PREFIX) and path.startswith(_tmpdir())


def find_orphans() -> list[tuple[int, str]]:
    """(pid, command) for every live extractor-browser process."""
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except Exception as e:  # pragma: no cover - ps should always exist
        log.warning("browser_reaper_ps_failed", error=str(e))
        return []

    found: list[tuple[int, str]] = []
    self_pid = os.getpid()
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        pid_str, _, command = line.partition(" ")
        try:
            pid = int(pid_str)
        except ValueError:
            continue
        if pid == self_pid:
            continue
        if _is_ours(command):
            found.append((pid, command))
    return found


def kill_orphans(*, reason: str = "startup") -> int:
    """SIGTERM every orphaned extractor browser. Returns the count signalled.

    SIGTERM (not SIGKILL) so Chromium tears down its renderers itself; killing
    only the root with SIGKILL would strand the children. Killing a renderer
    whose parent is already gone is harmless.
    """
    orphans = find_orphans()
    if not orphans:
        return 0
    killed = 0
    for pid, _command in orphans:
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except ProcessLookupError:
            pass  # already gone (parent teardown took it)
        except PermissionError:
            log.warning("browser_reaper_permission_denied", pid=pid)
        except Exception as e:
            log.warning("browser_reaper_kill_failed", pid=pid, error=str(e))
    if killed:
        log.warning("browser_reaper_killed_orphans", count=killed, reason=reason)
    return killed
