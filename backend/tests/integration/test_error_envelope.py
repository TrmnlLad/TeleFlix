"""All error paths emit the same envelope shape."""

from __future__ import annotations

import httpx


async def test_404_for_unknown_route(client: httpx.AsyncClient) -> None:
    resp = await client.get("/nope")
    assert resp.status_code == 404
    body = resp.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "NOT_FOUND"


async def test_405_for_wrong_method(client: httpx.AsyncClient) -> None:
    resp = await client.get("/resolve")
    assert resp.status_code == 405
    body = resp.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "METHOD_NOT_ALLOWED"


async def test_422_validation_error_shape(client: httpx.AsyncClient) -> None:
    resp = await client.post("/resolve", json={"type": "movie"})  # missing title
    assert resp.status_code == 422
    body = resp.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "errors" in body["error"]["details"]


async def test_envelope_includes_request_id(client: httpx.AsyncClient) -> None:
    resp = await client.post("/resolve", json={"type": "movie"})
    body = resp.json()
    rid = body["error"]["request_id"]
    assert rid
    assert resp.headers["X-Request-ID"] == rid


def _assert_envelope(body: dict) -> None:
    assert "error" in body
    err = body["error"]
    assert isinstance(err.get("code"), str) and err["code"]
    assert isinstance(err.get("message"), str) and err["message"]
    assert isinstance(err.get("request_id"), str) and err["request_id"]
