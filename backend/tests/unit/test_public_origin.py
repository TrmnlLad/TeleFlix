"""Rewritten HLS URLs must use the origin the browser used, including behind
Cloudflare Tunnel + the Vite proxy, where each hop appends to X-Forwarded-*."""

from __future__ import annotations

from starlette.requests import Request

from app.api.cuevana_stream_proxy import public_origin


def _req(headers: dict[str, str], host: str = "127.0.0.1:8001") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in {"host": host, **headers}.items()]
    return Request({"type": "http", "scheme": "http", "server": ("127.0.0.1", 8001),
                    "path": "/", "headers": raw, "query_string": b""})


def test_tunnel_plus_vite_proxy_keeps_https() -> None:
    r = _req({"x-forwarded-proto": "https,http",
              "x-forwarded-host": "teleflix.kurtschrute.xyz"},
             host="teleflix.kurtschrute.xyz")
    assert public_origin(r) == "https://teleflix.kurtschrute.xyz"


def test_lan_without_proxy_headers() -> None:
    assert public_origin(_req({}, host="192.168.0.226:5174")) == "http://192.168.0.226:5174"


def test_single_hop_proxy() -> None:
    r = _req({"x-forwarded-proto": "http", "x-forwarded-host": "teleflix.local:5174"})
    assert public_origin(r) == "http://teleflix.local:5174"
