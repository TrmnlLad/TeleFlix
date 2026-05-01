"""Health, readiness, version endpoints."""

from __future__ import annotations

import httpx
import respx


async def test_healthz(client: httpx.AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_version(client: httpx.AsyncClient) -> None:
    resp = await client.get("/version")
    assert resp.status_code == 200
    body = resp.json()
    assert body["version"]
    assert body["environment"] == "dev"


async def test_readyz_ok_when_upstream_responds(client: httpx.AsyncClient) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.head("https://vidfast.pro/").respond(200)

        resp = await client.get("/readyz")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ready"
    assert body["checks"]["cache"]["ok"] is True
    assert body["checks"]["vidfast"]["ok"] is True


async def test_readyz_503_when_vidfast_5xx(client: httpx.AsyncClient) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.head("https://vidfast.pro/").respond(503)

        resp = await client.get("/readyz")

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["vidfast"]["ok"] is False
