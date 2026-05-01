"""Cloudflare challenge detection — feed crafted httpx.Response objects through the classifier."""

from __future__ import annotations

import httpx

from app.validation.probe import is_cloudflare_challenge


def _resp(
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    body: str = "",
) -> httpx.Response:
    return httpx.Response(status_code=status, headers=headers or {}, content=body.encode())


def test_clean_200_is_not_a_challenge() -> None:
    body = "<html><body>player</body></html>"
    assert not is_cloudflare_challenge(_resp(status=200, body=body), body)


def test_just_a_moment_body_is_a_challenge() -> None:
    body = "<html><body>Just a moment...</body></html>"
    assert is_cloudflare_challenge(_resp(status=200, body=body), body)


def test_cf_mitigated_header_is_a_challenge() -> None:
    body = "<html></html>"
    assert is_cloudflare_challenge(_resp(headers={"cf-mitigated": "challenge"}, body=body), body)


def test_403_with_cloudflare_server_is_a_challenge() -> None:
    body = ""
    resp = _resp(status=403, headers={"server": "cloudflare"}, body=body)
    assert is_cloudflare_challenge(resp, body)


def test_503_with_cloudflare_server_is_a_challenge() -> None:
    body = ""
    resp = _resp(status=503, headers={"server": "cloudflare"}, body=body)
    assert is_cloudflare_challenge(resp, body)


def test_403_without_cloudflare_marker_is_not() -> None:
    body = "<html><body>permission denied</body></html>"
    resp = _resp(status=403, headers={"server": "nginx"}, body=body)
    assert not is_cloudflare_challenge(resp, body)


def test_challenge_platform_marker_in_body() -> None:
    body = '<script src="/cdn-cgi/challenge-platform/h/g/scripts/foo.js"></script>'
    assert is_cloudflare_challenge(_resp(status=200, body=body), body)
