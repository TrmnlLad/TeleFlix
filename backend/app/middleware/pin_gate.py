"""PIN gate for the public hostname.

TeleFlix has no accounts: on the LAN anyone on the Wi-Fi can use it, which is
the point. The public hostname (Cloudflare Tunnel -> vite preview -> here)
must not be that open, so every request that came through the tunnel needs a
signed session cookie, minted by POST /auth/pin with the right PIN.

* "Public" = Cloudflare stamped the request (Cf-Connecting-Ip, which cloudflared
  always sets and a client cannot strip) or the Host is a configured public
  name. LAN requests carry neither and pass untouched.
* The PIN is either PUBLIC_PIN (plaintext, from backend/.env) or, taking
  precedence, PUBLIC_PIN_HASH (a salted scrypt hash, safe to commit), so a
  forgotten PIN can be reset through a normal deploy.
* Fail closed: with no PIN configured, public requests get 403.
* Brute force: a 5-digit PIN is only 100k guesses, so wrong guesses lock the
  client IP (5 per 15 min) and, past 20 failures in an hour from anyone, PIN
  entry for everybody for an hour. At that rate a full search takes ~7 months.
* The cookie is HMAC(key, expiry) where the key mixes in the PIN, so changing
  the PIN signs every device out.
* /metrics stays LAN-only even with a valid cookie.

Pure ASGI (not BaseHTTPMiddleware) so long HLS/segment responses stream
through without buffering.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import get_settings

COOKIE = "tf_pin"
SESSION_TTL_S = 30 * 24 * 3600
IP_MAX_FAILS, IP_WINDOW_S = 5, 15 * 60
GLOBAL_MAX_FAILS, GLOBAL_WINDOW_S = 20, 3600
OPEN_PATHS = {"/auth/status", "/auth/pin", "/auth/logout", "/healthz"}
LAN_ONLY_PREFIXES = ("/metrics",)
KEY_FILE = Path(__file__).resolve().parents[2] / ".cache" / "pin-gate.key"


class _Guard:
    """In-memory failure tracking. A restart forgets it, which is acceptable:
    restarts are rare and an attacker cannot trigger one."""

    def __init__(self) -> None:
        self.by_ip: dict[str, deque[float]] = {}
        self.all: deque[float] = deque()

    @staticmethod
    def _trim(q: deque[float], window: float, now: float) -> None:
        while q and q[0] <= now - window:
            q.popleft()

    def locked_for(self, ip: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        self._trim(self.all, GLOBAL_WINDOW_S, now)
        if len(self.all) >= GLOBAL_MAX_FAILS:
            return int(self.all[0] + GLOBAL_WINDOW_S - now) + 1
        q = self.by_ip.get(ip)
        if q:
            self._trim(q, IP_WINDOW_S, now)
            if len(q) >= IP_MAX_FAILS:
                return int(q[0] + IP_WINDOW_S - now) + 1
        return 0

    def fail(self, ip: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self.by_ip.setdefault(ip, deque()).append(now)
        self.all.append(now)
        if len(self.by_ip) > 10_000:  # bound memory under a spray of IPs
            self.by_ip.clear()

    def succeed(self, ip: str) -> None:
        self.by_ip.pop(ip, None)


guard = _Guard()
_key_cache: dict[str, bytes] = {}


def _parse_hash(value: str) -> tuple[int, int, int, int, bytes, bytes] | None:
    try:
        algo, log_n, r, p, length, salt, digest = value.split("$")
        if algo != "scrypt":
            return None
        return int(log_n), int(r), int(p), int(length), bytes.fromhex(salt), bytes.fromhex(digest)
    except ValueError:
        return None


def pin_configured() -> bool:
    s = get_settings()
    return bool(_parse_hash(s.public_pin_hash) or s.public_pin)


def pin_length() -> int:
    s = get_settings()
    parsed = _parse_hash(s.public_pin_hash)
    return parsed[3] if parsed else len(s.public_pin)


def pin_matches(candidate: str) -> bool:
    """Constant-time check against the hash if one is set, else PUBLIC_PIN."""
    s = get_settings()
    parsed = _parse_hash(s.public_pin_hash)
    if parsed:
        log_n, r, p, _, salt, digest = parsed
        got = hashlib.scrypt(candidate.encode(), salt=salt, n=1 << log_n, r=r, p=p,
                             maxmem=128 * 1024 * 1024, dklen=len(digest))
        return hmac.compare_digest(got, digest)
    return bool(s.public_pin) and hmac.compare_digest(candidate.encode(), s.public_pin.encode())


def _pin_material() -> bytes:
    """What the cookie key mixes in, so changing the PIN signs everyone out."""
    s = get_settings()
    return (s.public_pin_hash if _parse_hash(s.public_pin_hash) else s.public_pin).encode()


def _key() -> bytes:
    s = get_settings()
    base = s.public_pin_secret.encode()
    if not base:
        if "file" not in _key_cache:
            try:
                _key_cache["file"] = KEY_FILE.read_bytes()
            except FileNotFoundError:
                KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
                KEY_FILE.write_bytes(secrets.token_bytes(32))
                KEY_FILE.chmod(0o600)
                _key_cache["file"] = KEY_FILE.read_bytes()
        base = _key_cache["file"]
    return hashlib.sha256(b"teleflix-pin-gate\0" + base + b"\0" + _pin_material()).digest()


def make_cookie(now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + SESSION_TTL_S)
    sig = hmac.new(_key(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def cookie_ok(value: str | None, now: float | None = None) -> bool:
    if not value or "." not in value:
        return False
    exp_s, sig = value.split(".", 1)
    if not exp_s.isdigit() or int(exp_s) < (time.time() if now is None else now):
        return False
    want = hmac.new(_key(), exp_s.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, sig)


def _headers(scope: dict[str, Any]) -> dict[str, str]:
    return {k.decode("latin-1"): v.decode("latin-1") for k, v in scope.get("headers", [])}


def is_public(headers: dict[str, str]) -> bool:
    if headers.get("cf-connecting-ip") or headers.get("cf-ray"):
        return True
    hosts = {h.strip().lower() for h in get_settings().public_hosts.split(",") if h.strip()}
    for name in ("x-forwarded-host", "host"):
        for hop in headers.get(name, "").split(","):
            if hop.strip().split(":")[0].lower() in hosts:
                return True
    return False


def client_ip(headers: dict[str, str]) -> str:
    return (headers.get("cf-connecting-ip") or headers.get("x-forwarded-for", "").split(",")[0]).strip() or "?"


def _cookie(headers: dict[str, str]) -> str | None:
    for part in headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return v
    return None


def _with_hsts(send: Any) -> Any:
    """Tell browsers to use https for this host from now on."""

    async def wrapped(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            message = {**message, "headers": [*message.get("headers", []),
                       (b"strict-transport-security", b"max-age=31536000")]}
        await send(message)

    return wrapped


async def _reply(send: Any, status: int, code: str, message: str) -> None:
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class PinGateMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = _headers(scope)
        if not is_public(headers):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        # Over plain http the Secure session cookie can't be stored, so a
        # browser would pass the PIN and then fail every call. Force https.
        proto = headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto == "http" and scope["type"] == "http":
            host = headers.get("x-forwarded-host", headers.get("host", "")).split(",")[0].strip()
            qs = scope.get("query_string", b"").decode("latin-1")
            location = f"https://{host}{path}" + (f"?{qs}" if qs else "")
            await send({"type": "http.response.start", "status": 308, "headers": [
                (b"location", location.encode("latin-1")), (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return None
        if proto == "https" and scope["type"] == "http":
            send = _with_hsts(send)
        if path.startswith(LAN_ONLY_PREFIXES):
            return await _reply(send, 404, "NOT_FOUND", "Not available on the public site.")
        if path in OPEN_PATHS:
            return await self.app(scope, receive, send)
        if not pin_configured():
            return await _reply(send, 403, "PUBLIC_DISABLED", "Public access is not configured.")
        if not cookie_ok(_cookie(headers)):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4401})
                return None
            return await _reply(send, 401, "PIN_REQUIRED", "Enter the PIN.")
        return await self.app(scope, receive, send)


router = APIRouter(prefix="/auth", tags=["auth"])


class PinIn(BaseModel):
    pin: str


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    h = dict(request.headers)
    if not is_public(h):
        return {"required": False, "ok": True, "locked_s": 0}
    return {"required": True, "ok": cookie_ok(request.cookies.get(COOKIE)),
            "locked_s": guard.locked_for(client_ip(h)),
            "configured": pin_configured(),
            "pin_length": pin_length()}


@router.post("/pin")
async def submit_pin(body: PinIn, request: Request) -> JSONResponse:
    h = dict(request.headers)
    if not is_public(h):
        return JSONResponse({"ok": True})
    if not pin_configured():
        return JSONResponse({"error": {"code": "PUBLIC_DISABLED", "message": "Public access is not configured."}}, 403)
    ip = client_ip(h)
    wait = guard.locked_for(ip)
    if wait:
        return JSONResponse({"error": {"code": "PIN_LOCKED", "message": "Too many tries.", "retry_s": wait}},
                            429, headers={"Retry-After": str(wait)})
    # scrypt takes ~0.1 s; keep it off the event loop so streams don't stutter.
    if not await asyncio.to_thread(pin_matches, body.pin.strip()):
        guard.fail(ip)
        return JSONResponse({"error": {"code": "PIN_WRONG", "message": "Wrong PIN.",
                                       "retry_s": guard.locked_for(ip)}}, 401)
    guard.succeed(ip)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(COOKIE, make_cookie(), max_age=SESSION_TTL_S, httponly=True,
                    secure=True, samesite="lax", path="/")
    return resp


@router.post("/logout")
async def logout() -> JSONResponse:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


def register_pin_gate(app: FastAPI) -> None:
    """Call after every other add_middleware so the gate is outermost."""
    app.add_middleware(PinGateMiddleware)
    app.include_router(router)
