#!/usr/bin/env python3
"""For one TMDB ID, hit /resolve once per server name to see which ones actually
switch. Reports pass/fail per server with a token diff so we can tell if extraction
returned a fresh m3u8 or fell back to the default.
"""

from __future__ import annotations

import asyncio
import sys

import httpx

BACKEND = "http://localhost:8001"
SERVERS = [
    "vEdge",
    "vRapid",
    "Max",
    "Alpha",
    "vFast",
    "Charlie",
    "Oscar",
]


def short_token(m3u8_url: str | None) -> str:
    if not m3u8_url:
        return "—"
    parts = m3u8_url.split("/")
    if len(parts) >= 3:
        return parts[2][:14] + "…"
    return m3u8_url[:14]


async def main(tmdb_id: int) -> None:
    async with httpx.AsyncClient(timeout=120.0) as client:
        # Default extraction first to see baseline.
        print(f"# Cycling all servers for tmdb={tmdb_id}\n")
        print(f"{'requested':<10} {'returned':<10} {'token':<18} {'switched?':<10}")
        print("-" * 56)

        baseline = await client.post(
            f"{BACKEND}/resolve",
            json={
                "tmdb_id": tmdb_id,
                "type": "movie",
                "extract_stream": True,
                "bypass_cache": True,
            },
        )
        bd = baseline.json()
        baseline_token = short_token(bd.get("m3u8"))
        baseline_server = bd.get("selected_server", "?")
        print(f"{'(default)':<10} {baseline_server:<10} {baseline_token:<18} —")

        for srv in SERVERS:
            r = await client.post(
                f"{BACKEND}/resolve",
                json={
                    "tmdb_id": tmdb_id,
                    "type": "movie",
                    "extract_stream": True,
                    "bypass_cache": True,
                    "server": srv,
                },
            )
            d = r.json()
            returned = d.get("selected_server", "?")
            tok = short_token(d.get("m3u8"))
            switched = "YES" if tok != baseline_token else "no"
            print(f"{srv:<10} {returned:<10} {tok:<18} {switched:<10}")


if __name__ == "__main__":
    tmdb_id = int(sys.argv[1]) if len(sys.argv) > 1 else 27205
    asyncio.run(main(tmdb_id))
