#!/usr/bin/env python3
"""TeleFlix continuous deployment agent: runs on the home server.

Pull-based, like Audra's. GitHub never reaches into this machine and no
workflow code runs here. Every minute this agent asks GitHub what `main` is,
and ships it only when all of these hold:

  1. It is a fast-forward of what the server runs now.
  2. The production tree has no uncommitted edits to tracked files (a
     hand-fix in progress is never overwritten; the agent waits).
  3. CI (`backend` and `frontend` jobs in .github/workflows/ci.yml) passed on
     exactly that commit.
  4. The same checks pass again here, in a separate staging worktree, with
     this machine's own Python, uv, Node and pnpm.

Then it deploys with the least disruption the change allows:
  - backend/ changed  -> `uv sync` if uv.lock changed, restart the backend
                         (deferred while someone is streaming, up to a limit).
  - frontend/ changed -> nothing to build: the frontend service is a Vite dev
                         server that hot-reloads changed files. `pnpm install`
                         and a frontend restart only when the lockfile changed.
A failed health check rolls everything back.

Every outcome is posted to the commit on GitHub as the `deploy/production`
status, and logged to /tmp/teleflix-deploy.log.

Controls:
  touch ~/.teleflix-deploy/PAUSED   stop deploying (remove the file to resume)
  deployer.py --once --dry-run      show what would happen, change nothing
  deployer.py --retry               forget the last failed commit and retry
  deployer.py --build-public        rebuild the public (tunnel) bundle now
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# ── Configuration ───────────────────────────────────────────────────────────
PROD = Path("/Users/chato/Desktop/TeleFlix")
REPO_SLUG = "TrmnlLad/TeleFlix"
SSH_URL = f"git@github.com:{REPO_SLUG}.git"
BRANCH = "main"
HOME = Path.home() / ".teleflix-deploy"
STAGE = HOME / "stage"
STATE_FILE = HOME / "state.json"
LOCK_FILE = HOME / "lock"
PAUSE_FILE = HOME / "PAUSED"
DEPLOY_KEY = HOME / "deploy_key"
LOG_FILE = Path("/tmp/teleflix-deploy.log")

UV = "/opt/homebrew/bin/uv"
PNPM = "/opt/homebrew/bin/pnpm"
NODE_BIN = "/opt/homebrew/opt/node@24/bin"
GH = "/opt/homebrew/bin/gh"

REQUIRED_CHECKS = {"backend", "frontend"}
STATUS_CONTEXT = "deploy/production"
UID = os.getuid()
BACKEND_LABEL = f"gui/{UID}/com.teleflix.backend"
FRONTEND_LABEL = f"gui/{UID}/com.teleflix.frontend"
BACKEND_PORT = 8001
HEALTH_URL = f"http://127.0.0.1:{BACKEND_PORT}/healthz"
FRONTEND_URL = "http://127.0.0.1:5174/"
#: The public hostname (Cloudflare Tunnel) is served a built bundle, not the
#: dev server: one request per asset instead of hundreds of ES modules.
WEB_LABEL = f"gui/{UID}/com.teleflix.web"
WEB_PLIST = Path.home() / "Library/LaunchAgents/com.teleflix.web.plist"
WEB_URL = "http://127.0.0.1:4175/"
PUBLIC_DIST = "dist-public"

#: While someone is streaming, a backend restart waits, at most this long.
MAX_STREAM_DEFER_SEC = 15 * 60
#: How long a restarted service gets to answer.
HEALTH_TIMEOUT_SEC = 60

ENV = {
    **os.environ,
    "PATH": f"{NODE_BIN}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    "GIT_SSH_COMMAND": (
        f"ssh -i {DEPLOY_KEY} -o IdentitiesOnly=yes "
        "-o StrictHostKeyChecking=accept-new -o BatchMode=yes"
    ),
    "GIT_TERMINAL_PROMPT": "0",
    "CI": "1",
}

DRY_RUN = False


# ── Plumbing ────────────────────────────────────────────────────────────────
def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}"
    print(line, flush=True)
    with LOG_FILE.open("a") as fh:
        fh.write(line + "\n")


class StepFailed(Exception):
    """A deploy step failed; the message says which and why."""


def run(cmd: list[str], cwd: Path, *, timeout: int = 900, check: bool = True,
        env: dict | None = None) -> str:
    proc = subprocess.run(
        cmd, cwd=cwd, env=env or ENV, capture_output=True, text=True, timeout=timeout
    )
    if check and proc.returncode != 0:
        tail = (proc.stdout + proc.stderr).strip().splitlines()[-25:]
        raise StepFailed(f"`{' '.join(cmd)}` failed in {cwd}:\n  " + "\n  ".join(tail))
    return proc.stdout.strip()


def git(*args: str, cwd: Path = PROD, check: bool = True) -> str:
    return run(["git", *args], cwd, timeout=180, check=check)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_FILE)


def post_status(sha: str, state: str, description: str) -> None:
    """Show the deploy outcome on the commit in GitHub. Never fatal."""
    if DRY_RUN:
        log(f"[dry-run] status {state}: {description}")
        return
    try:
        run([GH, "api", f"repos/{REPO_SLUG}/statuses/{sha}",
             "-f", f"state={state}", "-f", f"context={STATUS_CONTEXT}",
             "-f", f"description={description[:139]}"], PROD, timeout=30)
    except Exception as exc:  # noqa: BLE001 (reporting must not break a deploy)
        log(f"could not post commit status ({state}): {exc}")


def http_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001
        return False


# ── Gates ───────────────────────────────────────────────────────────────────
def ci_state(sha: str) -> str:
    """`success`, `pending` or `failure` for the required CI jobs on `sha`."""
    raw = run([GH, "api", f"repos/{REPO_SLUG}/commits/{sha}/check-runs?per_page=100",
               "--jq", "[.check_runs[] | {name, status, conclusion}]"], PROD, timeout=30)
    latest: dict[str, dict] = {}
    for r in json.loads(raw or "[]"):  # newest first: keep the first per name
        latest.setdefault(r["name"], r)
    if REQUIRED_CHECKS - latest.keys():
        return "pending"
    for name in REQUIRED_CHECKS:
        r = latest[name]
        if r["status"] != "completed":
            return "pending"
        if r["conclusion"] != "success":
            return "failure"
    return "success"


def streams_now() -> int:
    """Open connections into the backend: every playback (IPTV or a movie)
    holds one while it streams, and an idle backend has none."""
    out = run(["/usr/sbin/lsof", "-nP", f"-iTCP:{BACKEND_PORT}", "-sTCP:ESTABLISHED"],
              PROD, timeout=15, check=False)
    return sum(1 for line in out.splitlines()[1:] if f":{BACKEND_PORT}->" in line)


def changed_paths(old: str, new: str) -> list[str]:
    return [p for p in git("diff", "--name-only", old, new).splitlines() if p]


# ── Environments ────────────────────────────────────────────────────────────
def uv_sync(root: Path) -> None:
    # A clean env, so a VIRTUAL_ENV inherited from elsewhere cannot redirect it.
    env = {k: v for k, v in ENV.items() if k != "VIRTUAL_ENV"}
    run([UV, "sync", "--frozen", "-q"], root / "backend", env=env)


def pnpm_install(root: Path) -> None:
    run([PNPM, "install", "--frozen-lockfile", "--reporter=silent"], root / "frontend")


def verify_in_stage(sha: str) -> None:
    """Run CI's checks on `sha` in a separate worktree, on this machine."""
    if not STAGE.exists():
        git("worktree", "add", "--detach", str(STAGE), sha)
    else:
        git("checkout", "--detach", "--force", sha, cwd=STAGE)
        git("clean", "-fdx", "-e", "backend/.venv", "-e", "frontend/node_modules", cwd=STAGE)
    uv_sync(STAGE)
    pnpm_install(STAGE)
    backend, frontend = STAGE / "backend", STAGE / "frontend"
    run([str(backend / ".venv/bin/python"), "-c", "import app.main"], backend)
    run([str(backend / ".venv/bin/python"), "-m", "pytest", "-q"], backend)
    run([PNPM, "typecheck"], frontend)
    run([PNPM, "exec", "vite", "build", "--outDir", "dist", "--emptyOutDir"], frontend)


# ── Deploy steps ────────────────────────────────────────────────────────────
def build_public() -> bool:
    """Build the public bundle beside the live one and swap it in.

    Returns False (and does nothing) when the public web service is not
    installed on this machine. The previous bundle is kept as
    dist-public.prev for rollback.
    """
    if not WEB_PLIST.exists():
        return False
    frontend = PROD / "frontend"
    nxt, live, prev = (frontend / f"{PUBLIC_DIST}{s}" for s in (".next", "", ".prev"))
    shutil.rmtree(nxt, ignore_errors=True)
    run([PNPM, "exec", "vite", "build", "--outDir", nxt.name, "--emptyOutDir"], frontend)
    if not (nxt / "index.html").exists():
        raise StepFailed("public build produced no index.html")
    shutil.rmtree(prev, ignore_errors=True)
    if live.exists():
        live.rename(prev)
    nxt.rename(live)
    kickstart(WEB_LABEL)  # vite preview indexes files at start
    return True


def restore_public() -> None:
    frontend = PROD / "frontend"
    live, prev = frontend / PUBLIC_DIST, frontend / f"{PUBLIC_DIST}.prev"
    if prev.exists() and WEB_PLIST.exists():
        shutil.rmtree(live, ignore_errors=True)
        prev.rename(live)
        kickstart(WEB_LABEL)


def kickstart(label: str) -> None:
    run(["launchctl", "kickstart", "-k", label], PROD, timeout=60)


def wait_ok(url: str) -> bool:
    deadline = time.monotonic() + HEALTH_TIMEOUT_SEC
    time.sleep(2)
    while time.monotonic() < deadline:
        if http_ok(url):
            return True
        time.sleep(1.5)
    return False


def deploy(current: str, target: str, state: dict) -> None:
    paths = changed_paths(current, target)
    backend_changed = any(p.startswith("backend/") for p in paths)
    frontend_changed = any(p.startswith("frontend/") for p in paths)
    deps_py = "backend/uv.lock" in paths or "backend/pyproject.toml" in paths
    deps_js = "frontend/pnpm-lock.yaml" in paths or "frontend/package.json" in paths
    config_js = any(p in paths for p in ("frontend/vite.config.ts", "frontend/.env.example"))
    restart_frontend = deps_js or config_js

    if DRY_RUN:
        log(f"[dry-run] would deploy {target[:8]}: backend={backend_changed} "
            f"frontend={frontend_changed} deps_py={deps_py} deps_js={deps_js}")
        return

    post_status(target, "pending", "Deploying to the home server")
    git("merge", "--ff-only", target)
    try:
        if deps_py:
            uv_sync(PROD)
        if deps_js:
            pnpm_install(PROD)
        if backend_changed:
            kickstart(BACKEND_LABEL)
        if restart_frontend:
            kickstart(FRONTEND_LABEL)
        public = frontend_changed and build_public()
        if not wait_ok(HEALTH_URL):
            raise StepFailed("backend did not report healthy after the deploy")
        if not wait_ok(FRONTEND_URL):
            raise StepFailed("frontend did not answer after the deploy")
        if public and not wait_ok(WEB_URL):
            raise StepFailed("public web did not answer after the deploy")
    except Exception as exc:
        log(f"deploy of {target[:8]} FAILED, rolling back to {current[:8]}: {exc}")
        rollback(current, backend_changed, restart_frontend, deps_py, deps_js,
                 frontend_changed)
        state["last_failed"] = target
        save_state(state)
        post_status(target, "failure", f"Deploy failed and was rolled back: {str(exc)[:80]}")
        return

    state.update(last_deployed=target, last_deployed_at=int(time.time()))
    state.pop("pending_since", None)
    save_state(state)
    post_status(target, "success", "Deployed to the home server")
    log(f"deployed {target[:8]} (backend={'restarted' if backend_changed else 'untouched'}, "
        f"frontend={'restarted' if restart_frontend else ('hot-reloaded' if frontend_changed else 'untouched')}"
        f"{', public bundle rebuilt' if public else ''})")


def rollback(previous: str, backend_changed: bool, restart_frontend: bool,
             deps_py: bool, deps_js: bool, frontend_changed: bool = False) -> None:
    """Put the server back as it was. Untracked and ignored files (databases,
    .env, notes, certs) are never touched by `reset --hard`."""
    try:
        git("reset", "--hard", previous)
        if deps_py:
            uv_sync(PROD)
        if deps_js:
            pnpm_install(PROD)
        if backend_changed:
            kickstart(BACKEND_LABEL)
        if restart_frontend:
            kickstart(FRONTEND_LABEL)
        if frontend_changed:
            restore_public()
        healthy = wait_ok(HEALTH_URL) and wait_ok(FRONTEND_URL)
        log("rollback complete, server healthy again" if healthy
            else "ROLLBACK DID NOT RESTORE HEALTH, manual attention needed")
    except Exception as exc:  # noqa: BLE001
        log(f"ROLLBACK FAILED, manual attention needed: {exc}")


# ── Main ────────────────────────────────────────────────────────────────────
def once(retry: bool = False) -> None:
    state = load_state()
    if retry:
        state.pop("last_failed", None)
        save_state(state)
    if PAUSE_FILE.exists():
        return

    git("fetch", "--quiet", SSH_URL, f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    target = git("rev-parse", f"origin/{BRANCH}")
    current = git("rev-parse", "HEAD")
    if target == current:
        return
    if state.get("last_failed") == target:
        return  # already failed; wait for a new commit (or --retry)
    fast_forward = subprocess.run(
        ["git", "merge-base", "--is-ancestor", current, target], cwd=PROD, env=ENV
    ).returncode == 0
    if not fast_forward:
        log(f"main ({target[:8]}) is not a fast-forward of the server ({current[:8]}), "
            "refusing to deploy; reconcile manually")
        state["last_failed"] = target
        save_state(state)
        post_status(target, "error", "Not a fast-forward of the server, not deployed")
        return
    if git("status", "--porcelain", "--untracked-files=no"):
        if state.get("dirty_logged") != target:
            log("server tree has uncommitted edits to tracked files, waiting")
            state["dirty_logged"] = target
            save_state(state)
        return

    ci = ci_state(target)
    if ci == "pending":
        return
    if ci == "failure":
        log(f"CI failed on {target[:8]}, not deploying")
        state["last_failed"] = target
        save_state(state)
        post_status(target, "failure", "CI failed, not deployed")
        return

    # A backend restart cuts every stream; wait for a quiet moment, not forever.
    backend_changes = any(p.startswith("backend/") for p in changed_paths(current, target))
    if backend_changes and not DRY_RUN and streams_now() > 0:
        since = state.setdefault("pending_since", {}).setdefault(target, int(time.time()))
        save_state(state)
        waited = int(time.time()) - since
        if waited < MAX_STREAM_DEFER_SEC:
            if waited == 0:
                log(f"{target[:8]} ready; waiting for streams to finish before restarting")
            return
        log(f"{target[:8]} waited {waited // 60} min for a quiet moment, deploying anyway")

    log(f"verifying {target[:8]} in staging ({STAGE})")
    try:
        verify_in_stage(target)
    except StepFailed as exc:
        log(f"staging verification FAILED for {target[:8]}: {exc}")
        state["last_failed"] = target
        save_state(state)
        post_status(target, "failure", "Checks failed on the home server, not deployed")
        return
    deploy(current, target, state)


def main() -> int:
    global DRY_RUN
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--once", action="store_true", help="run one cycle (default)")
    parser.add_argument("--dry-run", action="store_true", help="change nothing")
    parser.add_argument("--retry", action="store_true", help="retry the last failed commit")
    parser.add_argument("--build-public", action="store_true",
                        help="(re)build the public bundle for the current checkout and exit")
    args = parser.parse_args()
    DRY_RUN = args.dry_run
    HOME.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # a deploy is already running
        try:
            if args.build_public:
                ok = build_public() and wait_ok(WEB_URL)
                log(f"public bundle {'rebuilt and serving' if ok else 'NOT built (service missing or unhealthy)'}")
                return 0 if ok else 1
            once(retry=args.retry)
        except Exception as exc:  # noqa: BLE001 (the next cycle retries)
            log(f"deploy cycle error: {exc}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
