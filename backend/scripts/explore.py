#!/usr/bin/env python3
"""Interactive CLI for testing the TeleFlix backend end-to-end.

Flow:
  1. Verifies the backend is reachable on localhost:8001.
  2. Prompts for a title.
  3. Searches TMDB for matches across both movies AND TV.
  4. You pick one. If it's a series, you then pick a season and an episode.
  5. The picked item is sent to the backend's POST /resolve endpoint.
  6. Prints the resolved VidFast URL (or the structured error if anything failed).

Usage:
  make explore                         # interactive
  uv run python scripts/explore.py     # same thing
  BACKEND_BASE=http://other-host:9000 uv run python scripts/explore.py

Requires:
  - Backend running on $BACKEND_BASE (default http://localhost:8001) — `make dev` in another shell.
  - TMDB_API_KEY set in backend/.env.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Callable

import httpx


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(Path(__file__).resolve().parent.parent / ".env")

TMDB_BASE = "https://api.themoviedb.org/3"
BACKEND_BASE = os.getenv("BACKEND_BASE", "http://localhost:8001")
TMDB_TOKEN = os.getenv("TMDB_API_KEY", "")

CYAN = "\033[36m"
YELLOW = "\033[33m"
GREEN = "\033[32m"
RED = "\033[31m"
DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"


def c(color: str, text: str) -> str:
    return f"{color}{text}{RESET}" if sys.stdout.isatty() else text


def prompt(s: str) -> str:
    try:
        return input(s).strip()
    except (KeyboardInterrupt, EOFError):
        print("\nbye.")
        sys.exit(0)


def pick(items: list[Any], label: str, formatter: Callable[[Any], str]) -> int:
    if not items:
        print(c(RED, f"No {label}s found."))
        sys.exit(1)
    for i, item in enumerate(items, 1):
        print(f"  {c(CYAN, str(i).rjust(3))}. {formatter(item)}")
    while True:
        choice = prompt(c(BOLD, f"\nPick a {label} [1-{len(items)}] (q to quit): "))
        if choice.lower() in ("q", "quit", "exit"):
            sys.exit(0)
        try:
            idx = int(choice)
            if 1 <= idx <= len(items):
                return idx - 1
        except ValueError:
            pass
        print(c(RED, "Invalid choice."))


async def tmdb_get(
    client: httpx.AsyncClient,
    path: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {TMDB_TOKEN}", "Accept": "application/json"}
    r = await client.get(f"{TMDB_BASE}{path}", headers=headers, params=params, timeout=10)
    if r.status_code == 401:
        print(c(RED, "✗ TMDB rejected our token. Check TMDB_API_KEY in backend/.env"))
        sys.exit(2)
    r.raise_for_status()
    return r.json()


async def search_tmdb(client: httpx.AsyncClient, query: str) -> list[dict[str, Any]]:
    movie_data, tv_data = await asyncio.gather(
        tmdb_get(client, "/search/movie", {"query": query, "include_adult": "false"}),
        tmdb_get(client, "/search/tv", {"query": query, "include_adult": "false"}),
    )

    def annotate(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
        return [{**r, "_type": kind} for r in items]

    candidates = annotate(movie_data.get("results", [])[:8], "movie") + annotate(
        tv_data.get("results", [])[:8], "series"
    )

    def popularity(c: dict[str, Any]) -> float:
        try:
            return float(c.get("popularity", 0))
        except (TypeError, ValueError):
            return 0.0

    candidates.sort(key=popularity, reverse=True)
    return candidates[:15]


def fmt_candidate(item: dict[str, Any]) -> str:
    if item["_type"] == "movie":
        title = item.get("title") or item.get("original_title") or "Untitled"
        date = item.get("release_date", "")
    else:
        title = item.get("name") or item.get("original_name") or "Untitled"
        date = item.get("first_air_date", "")
    year = date[:4] if date else "????"
    kind_tag = c(YELLOW, f"[{item['_type']:>6}]")
    pop = f"pop {float(item.get('popularity', 0)):>6.1f}"
    return f"{kind_tag} {title:<45} ({year})  {c(DIM, f'tmdb:{item['id']}  {pop}')}"


async def list_seasons(client: httpx.AsyncClient, tmdb_id: int) -> list[dict[str, Any]]:
    data = await tmdb_get(client, f"/tv/{tmdb_id}")
    seasons = [s for s in data.get("seasons", []) if s.get("season_number", 0) >= 1]
    seasons.sort(key=lambda s: s.get("season_number", 0))
    return seasons


def fmt_season(s: dict[str, Any]) -> str:
    n = s.get("season_number", 0)
    count = s.get("episode_count", 0)
    air = s.get("air_date", "")
    name = s.get("name") or f"Season {n}"
    return f"S{n:>2}  {name:<25} {c(DIM, f'{count} eps  ({air[:4] if air else '?'})')}"


async def list_episodes(
    client: httpx.AsyncClient, tmdb_id: int, season: int
) -> list[dict[str, Any]]:
    data = await tmdb_get(client, f"/tv/{tmdb_id}/season/{season}")
    return list(data.get("episodes", []))


def fmt_episode(e: dict[str, Any]) -> str:
    n = e.get("episode_number", 0)
    name = e.get("name", "")
    air = e.get("air_date", "")
    return f"E{n:>2}  {name:<45} {c(DIM, air or '')}"


async def resolve_via_backend(
    client: httpx.AsyncClient,
    *,
    title: str,
    type_: str,
    season: int | None = None,
    episode: int | None = None,
    year: int | None = None,
) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"title": title, "type": type_}
    if season is not None:
        body["season"] = season
    if episode is not None:
        body["episode"] = episode
    if year is not None:
        body["year"] = year
    r = await client.post(f"{BACKEND_BASE}/resolve", json=body, timeout=20)
    return r.status_code, r.json()


def display_result(status: int, body: dict[str, Any]) -> None:
    print()
    if status == 200:
        print(c(GREEN, f"✓ {status} OK"))
        print(f"  {c(BOLD, 'stream_url'):<25} {c(CYAN, body['stream_url'])}")
        print(f"  {c(BOLD, 'imdb_id'):<25} {body['imdb_id']}")
        print(f"  {c(BOLD, 'tmdb_id'):<25} {body['tmdb_id']}")
        print(f"  {c(BOLD, 'canonical_title'):<25} {body['canonical_title']}")
        print(f"  {c(BOLD, 'year'):<25} {body.get('year')}")
        print(f"  {c(BOLD, 'resolved_at'):<25} {body['resolved_at']}")
        print()
        print(c(DIM, f"  Open in browser:  open '{body['stream_url']}'"))
    else:
        err = body.get("error", {})
        print(c(RED, f"✗ {status} {err.get('code', 'ERROR')}"))
        print(f"  {c(BOLD, 'message'):<15} {err.get('message')}")
        if err.get("details"):
            print(f"  {c(BOLD, 'details'):<15} {err['details']}")
        print(c(DIM, f"  request_id:    {err.get('request_id')}"))


async def ensure_backend_up(client: httpx.AsyncClient) -> None:
    try:
        r = await client.get(f"{BACKEND_BASE}/healthz", timeout=2)
    except httpx.RequestError as e:
        print(c(RED, f"✗ Backend at {BACKEND_BASE} unreachable: {e}"))
        print(c(DIM, "  Run `make dev` in another shell first."))
        sys.exit(1)
    if r.status_code != 200:
        print(c(RED, f"✗ Backend at {BACKEND_BASE} returned {r.status_code}"))
        sys.exit(1)
    print(c(GREEN, f"✓ Backend OK at {BACKEND_BASE}"))


async def main() -> None:
    if not TMDB_TOKEN:
        print(c(RED, "✗ TMDB_API_KEY is not set in backend/.env"))
        print(c(DIM, "  Get one at https://www.themoviedb.org/settings/api (free, ~1 minute)."))
        print(c(DIM, "  Copy the 'API Read Access Token' (long JWT-shaped string) into .env."))
        sys.exit(1)

    async with httpx.AsyncClient() as client:
        await ensure_backend_up(client)

        query = prompt(c(BOLD, "\nTitle: "))
        if not query:
            return

        print(c(DIM, f"Searching TMDB for {query!r}..."))
        candidates = await search_tmdb(client, query)
        if not candidates:
            print(c(RED, "No matches on TMDB."))
            return

        print(c(BOLD, f"\nFound {len(candidates)} matches:"))
        idx = pick(candidates, "match", fmt_candidate)
        chosen = candidates[idx]

        type_ = chosen["_type"]
        title = chosen.get("title") or chosen.get("name") or "Unknown"
        date = chosen.get("release_date") or chosen.get("first_air_date") or ""
        year = int(date[:4]) if date[:4].isdigit() else None
        tmdb_id = int(chosen["id"])

        print()
        print(c(GREEN, f"→ {title} ({year})  type={type_}  tmdb={tmdb_id}"))

        if type_ == "movie":
            print(c(DIM, "\nResolving via backend..."))
            status, body = await resolve_via_backend(
                client, title=title, type_="movie", year=year
            )
            display_result(status, body)
            return

        print(c(DIM, f"\nFetching seasons for {title}..."))
        seasons = await list_seasons(client, tmdb_id)
        if not seasons:
            print(c(RED, "No seasons listed on TMDB."))
            return

        print(c(BOLD, f"\nSeasons ({len(seasons)}):"))
        s_idx = pick(seasons, "season", fmt_season)
        season = seasons[s_idx]
        season_num = int(season["season_number"])

        print(c(DIM, f"\nFetching episodes for S{season_num}..."))
        episodes = await list_episodes(client, tmdb_id, season_num)
        if not episodes:
            print(c(RED, "No episodes listed."))
            return

        print(c(BOLD, f"\nEpisodes in S{season_num} ({len(episodes)}):"))
        e_idx = pick(episodes, "episode", fmt_episode)
        episode = episodes[e_idx]
        ep_num = int(episode["episode_number"])

        print(c(DIM, f"\nResolving S{season_num}E{ep_num} via backend..."))
        status, body = await resolve_via_backend(
            client,
            title=title,
            type_="series",
            season=season_num,
            episode=ep_num,
            year=year,
        )
        display_result(status, body)


if __name__ == "__main__":
    asyncio.run(main())
