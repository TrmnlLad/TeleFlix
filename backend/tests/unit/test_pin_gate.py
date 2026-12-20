"""The public-hostname PIN gate: LAN untouched, tunnel traffic needs the cookie."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.middleware import pin_gate

CF = {"cf-connecting-ip": "203.0.113.7"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("PUBLIC_PIN", "24680")
    monkeypatch.setenv("PUBLIC_PIN_SECRET", "test-secret")
    monkeypatch.setenv("PUBLIC_PIN_HASH", "")  # plaintext mode; hash mode tested below
    get_settings.cache_clear()
    pin_gate.guard.__init__()
    app = FastAPI()

    @app.get("/profiles")
    async def profiles() -> list[str]:
        return ["a"]

    @app.get("/metrics")
    async def metrics() -> str:
        return "m"

    pin_gate.register_pin_gate(app)
    # Secure cookies need an https base URL to be sent back by the test client.
    yield TestClient(app, base_url="https://testserver")
    get_settings.cache_clear()


def test_lan_needs_no_pin(client: TestClient) -> None:
    assert client.get("/profiles").json() == ["a"]
    assert client.get("/auth/status").json()["required"] is False


def test_tunnel_requires_pin(client: TestClient) -> None:
    r = client.get("/profiles", headers=CF)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "PIN_REQUIRED"


def test_public_host_without_cf_headers_is_gated(client: TestClient) -> None:
    r = client.get("/profiles", headers={"host": "teleflix.kurtschrute.xyz"})
    assert r.status_code == 401


def test_right_pin_sets_cookie_and_unlocks(client: TestClient) -> None:
    r = client.post("/auth/pin", json={"pin": "24680"}, headers=CF)
    assert r.status_code == 200
    assert "tf_pin=" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"]
    assert client.get("/profiles", headers=CF).json() == ["a"]
    assert client.get("/auth/status", headers=CF).json()["ok"] is True


def test_metrics_stay_lan_only(client: TestClient) -> None:
    client.post("/auth/pin", json={"pin": "24680"}, headers=CF)
    assert client.get("/metrics", headers=CF).status_code == 404
    assert client.get("/metrics").status_code == 200


def test_forged_or_expired_cookie_rejected(client: TestClient) -> None:
    client.cookies.set("tf_pin", "9999999999.deadbeef")
    assert client.get("/profiles", headers=CF).status_code == 401
    client.cookies.set("tf_pin", pin_gate.make_cookie(now=0))  # expired long ago
    assert client.get("/profiles", headers=CF).status_code == 401


def test_changing_pin_invalidates_sessions(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    cookie = pin_gate.make_cookie()
    assert pin_gate.cookie_ok(cookie)
    monkeypatch.setenv("PUBLIC_PIN", "13579")
    get_settings.cache_clear()
    assert not pin_gate.cookie_ok(cookie)


def test_wrong_pins_lock_the_ip(client: TestClient) -> None:
    for _ in range(pin_gate.IP_MAX_FAILS):
        assert client.post("/auth/pin", json={"pin": "00000"}, headers=CF).status_code == 401
    r = client.post("/auth/pin", json={"pin": "24680"}, headers=CF)  # even the right one
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) > 0
    other = {"cf-connecting-ip": "198.51.100.9"}
    assert client.post("/auth/pin", json={"pin": "24680"}, headers=other).status_code == 200


def test_global_lock_after_spray(client: TestClient) -> None:
    for i in range(pin_gate.GLOBAL_MAX_FAILS):
        client.post("/auth/pin", json={"pin": "00000"}, headers={"cf-connecting-ip": f"10.0.{i}.1"})
    r = client.post("/auth/pin", json={"pin": "24680"}, headers={"cf-connecting-ip": "10.9.9.9"})
    assert r.status_code == 429


def test_no_pin_configured_fails_closed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_PIN", "")
    get_settings.cache_clear()
    assert client.get("/profiles", headers=CF).status_code == 403
    assert client.post("/auth/pin", json={"pin": ""}, headers=CF).status_code == 403
    assert client.get("/profiles").status_code == 200


def test_tunnel_http_redirects_to_https(client: TestClient) -> None:
    r = client.get("/profiles?x=1", headers={**CF, "x-forwarded-proto": "http,http",
                   "x-forwarded-host": "teleflix.kurtschrute.xyz"}, follow_redirects=False)
    assert r.status_code == 308
    assert r.headers["location"] == "https://teleflix.kurtschrute.xyz/profiles?x=1"


def test_tunnel_https_sends_hsts_and_lan_does_not(client: TestClient) -> None:
    r = client.get("/auth/status", headers={**CF, "x-forwarded-proto": "https,http"})
    assert r.headers["strict-transport-security"].startswith("max-age=")
    assert "strict-transport-security" not in client.get("/auth/status").headers
    lan = client.get("/profiles", headers={"x-forwarded-proto": "http"})
    assert lan.status_code == 200


def _scrypt_hash(pin: str, log_n: int = 10) -> str:
    import hashlib

    salt = b"0123456789abcdef"
    digest = hashlib.scrypt(pin.encode(), salt=salt, n=1 << log_n, r=8, p=1, dklen=32)
    return f"scrypt${log_n}$8$1${len(pin)}${salt.hex()}${digest.hex()}"


def test_pin_hash_overrides_plain_pin(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_PIN_HASH", _scrypt_hash("11223344"))
    get_settings.cache_clear()
    status = client.get("/auth/status", headers=CF).json()
    assert status["configured"] is True
    assert status["pin_length"] == 8
    assert client.post("/auth/pin", json={"pin": "24680"}, headers=CF).status_code == 401
    assert client.post("/auth/pin", json={"pin": "11223344"}, headers=CF).status_code == 200
    assert client.get("/profiles", headers=CF).json() == ["a"]


def test_pin_hash_alone_is_enough(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_PIN", "")
    monkeypatch.setenv("PUBLIC_PIN_HASH", _scrypt_hash("11223344"))
    get_settings.cache_clear()
    assert client.get("/profiles", headers=CF).status_code == 401
    assert client.post("/auth/pin", json={"pin": "11223344"}, headers=CF).status_code == 200


def test_malformed_pin_hash_falls_back_to_plain_pin(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PUBLIC_PIN_HASH", "not-a-hash")
    get_settings.cache_clear()
    assert client.post("/auth/pin", json={"pin": "24680"}, headers=CF).status_code == 200


def test_committed_default_hash_parses() -> None:
    from app.config import Settings

    parsed = pin_gate._parse_hash(Settings.model_fields["public_pin_hash"].default)
    assert parsed is not None and parsed[3] >= 8
