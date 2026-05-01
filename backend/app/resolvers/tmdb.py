"""TMDB resolver — title (+ optional year) → ResolvedTitle (TMDB ID, IMDB ID, canonical title).

Auth: TMDB v4 read access token (Bearer). The same token is used for v3 endpoints under /3/.
"""

from __future__ import annotations

from typing import Any, Literal

import httpx
from rapidfuzz import fuzz

from app.cache.factory import get_cache
from app.config import get_settings
from app.errors import (
    AmbiguousTitle,
    ConfigurationError,
    EpisodeNotFound,
    TitleNotFound,
    UpstreamBlocked,
)
from app.http.client import get_tmdb_client, get_tmdb_semaphore, request_with_timeout
from app.logging_config import get_logger
from app.models.internal import ResolvedTitle

ContentType = Literal["movie", "series"]

log = get_logger(__name__)

FUZZY_DECISIVE_SCORE = 85
FUZZY_DECISIVE_MARGIN = 10
MAX_AMBIGUOUS_CANDIDATES = 5


async def find_title(
    *,
    title: str,
    type: ContentType,
    year: int | None = None,
) -> dict[str, Any]:
    """Search TMDB and pick the best match. Returns the raw TMDB result dict.

    Does NOT fetch the IMDB external_id — call attach_imdb_id() for that. Splitting these
    lets the route handler run episode validation between them, so we don't pay for an
    external_ids round-trip on episodes that don't exist.
    """
    settings = get_settings()
    if not settings.tmdb_api_key:
        raise ConfigurationError(
            "TMDB_API_KEY is not configured.",
            details={"hint": "Set TMDB_API_KEY in your environment."},
        )

    results = await _search(title=title, type=type, year=year)
    if not results:
        raise TitleNotFound(
            f"No match for {title!r} on TMDB.",
            details={"query": title, "year": year, "type": type},
        )
    return _pick_best_match(query=title, results=results, type=type, year=year)


async def find_by_tmdb_id(*, tmdb_id: int, type: ContentType) -> dict[str, Any]:
    """Fetch a TMDB title directly by ID. Used when the frontend already knows the ID and
    we want to skip the search/disambiguation step entirely.

    Raises:
        TitleNotFound: if TMDB has no record at this ID.
    """
    settings = get_settings()
    if not settings.tmdb_api_key:
        raise ConfigurationError(
            "TMDB_API_KEY is not configured.",
            details={"hint": "Set TMDB_API_KEY in your environment."},
        )
    path = f"/{'movie' if type == 'movie' else 'tv'}/{tmdb_id}"
    response = await _tmdb_get(path)
    if response.status_code == 404:
        raise TitleNotFound(
            f"TMDB has no {type} with id {tmdb_id}.",
            details={"tmdb_id": tmdb_id, "type": type},
        )
    _raise_for_status(response, context="find_by_tmdb_id")
    payload = response.json()
    if not isinstance(payload, dict):
        raise TitleNotFound(
            f"TMDB returned unexpected payload for id {tmdb_id}.",
            details={"tmdb_id": tmdb_id, "type": type},
        )
    return payload


async def attach_imdb_id(*, candidate: dict[str, Any], type: ContentType) -> ResolvedTitle:
    """Given a TMDB result dict, fetch its IMDB external_id and assemble a ResolvedTitle."""
    settings = get_settings()
    cache = get_cache()

    tmdb_id = int(candidate["id"])
    canonical_title = _candidate_title(candidate, type)
    candidate_year = _candidate_year(candidate, type)

    cache_key = f"tmdb:resolved:{type}:{tmdb_id}"
    cached = await cache.get(cache_key)
    if cached is not None:
        return ResolvedTitle.model_validate(cached)

    imdb_id = await _fetch_imdb_id(type=type, tmdb_id=tmdb_id)
    if not imdb_id:
        raise TitleNotFound(
            f"TMDB has {canonical_title!r} but no IMDB ID for it.",
            details={"tmdb_id": tmdb_id},
        )

    resolved = ResolvedTitle(
        imdb_id=imdb_id,
        tmdb_id=tmdb_id,
        canonical_title=canonical_title,
        year=candidate_year,
        type=type,
    )
    await cache.set(cache_key, resolved.model_dump(mode="json"), ttl=settings.cache_ttl_title_s)
    return resolved


async def assert_episode_exists(*, tmdb_id: int, season: int, episode: int) -> None:
    """Hits /tv/{id}/season/{n} and validates the requested episode is present."""
    response = await _tmdb_get(f"/tv/{tmdb_id}/season/{season}")
    if response.status_code == 404:
        raise EpisodeNotFound(
            f"Season {season} not found for TMDB id {tmdb_id}.",
            details={"tmdb_id": tmdb_id, "season": season, "episode": episode},
        )
    _raise_for_status(response, context="episode_validation")
    payload = response.json()
    episodes = payload.get("episodes", [])
    if not any(ep.get("episode_number") == episode for ep in episodes):
        raise EpisodeNotFound(
            f"S{season}E{episode} does not exist for TMDB id {tmdb_id}.",
            details={"tmdb_id": tmdb_id, "season": season, "episode": episode},
        )


async def _search(*, title: str, type: ContentType, year: int | None) -> list[dict[str, Any]]:
    path = "/search/movie" if type == "movie" else "/search/tv"
    params: dict[str, Any] = {"query": title, "include_adult": "false"}
    if year is not None:
        params["year" if type == "movie" else "first_air_date_year"] = year
    response = await _tmdb_get(path, params=params)
    _raise_for_status(response, context="search")
    payload = response.json()
    results = payload.get("results", [])
    return list(results) if isinstance(results, list) else []


async def _fetch_imdb_id(*, type: ContentType, tmdb_id: int) -> str | None:
    settings = get_settings()
    cache = get_cache()
    cache_key = f"tmdb:ext_ids:{type}:{tmdb_id}"
    cached = await cache.get(cache_key)
    if cached is not None and isinstance(cached, dict):
        imdb_id = cached.get("imdb_id")
        return imdb_id if isinstance(imdb_id, str) else None

    path = f"/{'movie' if type == 'movie' else 'tv'}/{tmdb_id}/external_ids"
    response = await _tmdb_get(path)
    _raise_for_status(response, context="external_ids")
    payload = response.json()
    imdb_id = payload.get("imdb_id")
    imdb_id = imdb_id if isinstance(imdb_id, str) and imdb_id else None

    await cache.set(cache_key, {"imdb_id": imdb_id}, ttl=settings.cache_ttl_title_s * 4)
    return imdb_id


async def _tmdb_get(path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
    client = get_tmdb_client()
    sem = get_tmdb_semaphore()
    return await request_with_timeout(client, "GET", path, semaphore=sem, params=params)


def _raise_for_status(response: httpx.Response, *, context: str) -> None:
    if 200 <= response.status_code < 300:
        return
    if response.status_code == 401:
        raise ConfigurationError(
            "TMDB rejected our credentials.",
            details={"context": context, "status": response.status_code},
        )
    if response.status_code == 429:
        raise UpstreamBlocked(
            "TMDB rate-limited us.",
            details={"context": context},
        )
    if 500 <= response.status_code < 600:
        raise UpstreamBlocked(
            f"TMDB returned {response.status_code} for {context}.",
            details={"context": context, "status": response.status_code},
        )
    # 4xx other than 401/429 — likely a bug in our request shape
    raise UpstreamBlocked(
        f"TMDB returned {response.status_code} for {context}.",
        details={"context": context, "status": response.status_code},
    )


def _candidate_title(item: dict[str, Any], type: ContentType) -> str:
    key = "title" if type == "movie" else "name"
    title = item.get(key) or item.get("original_title") or item.get("original_name")
    return str(title) if title else "Unknown"


def _candidate_year(item: dict[str, Any], type: ContentType) -> int | None:
    key = "release_date" if type == "movie" else "first_air_date"
    raw = item.get(key)
    if not raw or not isinstance(raw, str) or len(raw) < 4:
        return None
    try:
        return int(raw[:4])
    except ValueError:
        return None


def _pick_best_match(
    *,
    query: str,
    results: list[dict[str, Any]],
    type: ContentType,
    year: int | None,
) -> dict[str, Any]:
    if len(results) == 1:
        return results[0]

    pool = results
    if year is not None:
        year_filtered = [r for r in pool if _candidate_year(r, type) == year]
        if len(year_filtered) == 1:
            return year_filtered[0]
        if year_filtered:
            pool = year_filtered

    query_lc = query.lower()
    scored: list[tuple[float, dict[str, Any]]] = sorted(
        ((fuzz.ratio(query_lc, _candidate_title(r, type).lower()), r) for r in pool),
        key=lambda x: x[0],
        reverse=True,
    )

    top_score, top = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else 0.0

    if top_score >= FUZZY_DECISIVE_SCORE and (top_score - second_score) >= FUZZY_DECISIVE_MARGIN:
        return top

    candidates = [
        {
            "tmdb_id": int(r["id"]),
            "title": _candidate_title(r, type),
            "year": _candidate_year(r, type),
            "score": float(score),
        }
        for score, r in scored[:MAX_AMBIGUOUS_CANDIDATES]
    ]
    raise AmbiguousTitle(
        f"Multiple matches for {query!r} on TMDB; please disambiguate.",
        details={"query": query, "year": year, "candidates": candidates},
    )
