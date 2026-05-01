"""End-to-end /resolve flow with respx-mocked TMDB and VidFast."""

from __future__ import annotations

from typing import Any

import httpx
import respx


async def test_resolve_movie_happy_path(
    client: httpx.AsyncClient,
    tmdb_movie_search_payload: dict[str, Any],
    tmdb_movie_external_ids: dict[str, Any],
    vidfast_ok_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200, json=tmdb_movie_search_payload
        )
        mock.get("https://api.themoviedb.org/3/movie/27205/external_ids").respond(
            200, json=tmdb_movie_external_ids
        )
        mock.get("https://vidfast.pro/movie/27205").respond(200, html=vidfast_ok_html)

        resp = await client.post("/resolve", json={"title": "Inception", "type": "movie"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["stream_url"] == "https://vidfast.pro/movie/27205"
    assert body["imdb_id"] == "tt1375666"
    assert body["tmdb_id"] == 27205
    assert body["canonical_title"] == "Inception"
    assert body["year"] == 2010
    assert body["type"] == "movie"
    assert body["source"] == "vidfast.pro"
    assert resp.headers.get("X-Request-ID")


async def test_resolve_series_happy_path(
    client: httpx.AsyncClient,
    tmdb_tv_search_payload: dict[str, Any],
    tmdb_tv_external_ids: dict[str, Any],
    tmdb_tv_season_payload: dict[str, Any],
    vidfast_ok_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/tv").respond(
            200, json=tmdb_tv_search_payload
        )
        mock.get("https://api.themoviedb.org/3/tv/48891/season/3").respond(
            200, json=tmdb_tv_season_payload
        )
        mock.get("https://api.themoviedb.org/3/tv/48891/external_ids").respond(
            200, json=tmdb_tv_external_ids
        )
        mock.get("https://vidfast.pro/tv/48891/3/1").respond(200, html=vidfast_ok_html)

        resp = await client.post(
            "/resolve",
            json={
                "title": "Brooklyn Nine-Nine",
                "type": "series",
                "season": 3,
                "episode": 1,
            },
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stream_url"] == "https://vidfast.pro/tv/48891/3/1?next-ep=2"
    assert body["imdb_id"] == "tt2467372"
    assert body["tmdb_id"] == 48891
    assert body["season"] == 3 and body["episode"] == 1


async def test_resolve_uses_cache_on_second_call(
    client: httpx.AsyncClient,
    tmdb_movie_search_payload: dict[str, Any],
    tmdb_movie_external_ids: dict[str, Any],
    vidfast_ok_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        search_route = mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200, json=tmdb_movie_search_payload
        )
        ext_route = mock.get("https://api.themoviedb.org/3/movie/27205/external_ids").respond(
            200, json=tmdb_movie_external_ids
        )
        probe_route = mock.get("https://vidfast.pro/movie/27205").respond(200, html=vidfast_ok_html)

        first = await client.post("/resolve", json={"title": "Inception", "type": "movie"})
        second = await client.post("/resolve", json={"title": "Inception", "type": "movie"})

    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["stream_url"] == second.json()["stream_url"]
    # Each upstream should be called exactly once thanks to the cache.
    assert search_route.call_count == 1
    assert ext_route.call_count == 1
    assert probe_route.call_count == 1


async def test_title_not_found_returns_envelope(
    client: httpx.AsyncClient,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200, json={"page": 1, "results": [], "total_results": 0}
        )

        resp = await client.post(
            "/resolve",
            json={"title": "ThisMovieDoesNotExistAnywhere", "type": "movie"},
        )

    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "TITLE_NOT_FOUND"
    assert "request_id" in body["error"]


async def test_episode_not_found_returns_envelope(
    client: httpx.AsyncClient,
    tmdb_tv_search_payload: dict[str, Any],
    tmdb_tv_season_payload: dict[str, Any],
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/tv").respond(
            200, json=tmdb_tv_search_payload
        )
        mock.get("https://api.themoviedb.org/3/tv/48891/season/3").respond(
            200, json=tmdb_tv_season_payload
        )

        resp = await client.post(
            "/resolve",
            json={
                "title": "Brooklyn Nine-Nine",
                "type": "series",
                "season": 3,
                "episode": 999,
            },
        )

    assert resp.status_code == 404
    body = resp.json()
    assert body["error"]["code"] == "EPISODE_NOT_FOUND"


async def test_cloudflare_challenge_returns_upstream_blocked(
    client: httpx.AsyncClient,
    tmdb_movie_search_payload: dict[str, Any],
    tmdb_movie_external_ids: dict[str, Any],
    vidfast_cf_challenge_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200, json=tmdb_movie_search_payload
        )
        mock.get("https://api.themoviedb.org/3/movie/27205/external_ids").respond(
            200, json=tmdb_movie_external_ids
        )
        mock.get("https://vidfast.pro/movie/27205").respond(
            200,
            html=vidfast_cf_challenge_html,
            headers={"server": "cloudflare", "cf-mitigated": "challenge"},
        )

        resp = await client.post("/resolve", json={"title": "Inception", "type": "movie"})

    assert resp.status_code == 502
    body = resp.json()
    assert body["error"]["code"] == "UPSTREAM_BLOCKED"


async def test_ambiguous_title_returns_candidates(
    client: httpx.AsyncClient,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200,
            json={
                "page": 1,
                "results": [
                    {"id": 1, "title": "The Killer", "release_date": "2023-10-27"},
                    {"id": 2, "title": "The Killer", "release_date": "1989-08-25"},
                    {"id": 3, "title": "The Killer", "release_date": "2017-08-10"},
                ],
                "total_results": 3,
            },
        )

        resp = await client.post("/resolve", json={"title": "The Killer", "type": "movie"})

    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == "AMBIGUOUS_TITLE"
    assert "candidates" in body["error"]["details"]
    assert len(body["error"]["details"]["candidates"]) >= 2


async def test_year_disambiguates(
    client: httpx.AsyncClient,
    vidfast_ok_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200,
            json={
                "page": 1,
                "results": [
                    {"id": 1, "title": "The Killer", "release_date": "2023-10-27"},
                    {"id": 2, "title": "The Killer", "release_date": "1989-08-25"},
                ],
                "total_results": 2,
            },
        )
        mock.get("https://api.themoviedb.org/3/movie/2/external_ids").respond(
            200, json={"imdb_id": "tt0097202"}
        )
        mock.get("https://vidfast.pro/movie/2").respond(200, html=vidfast_ok_html)

        resp = await client.post(
            "/resolve",
            json={"title": "The Killer", "type": "movie", "year": 1989},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["tmdb_id"] == 2


async def test_resolve_movie_by_tmdb_id_skips_search(
    client: httpx.AsyncClient,
    tmdb_movie_external_ids: dict[str, Any],
    vidfast_ok_html: str,
) -> None:
    """When tmdb_id is provided, /search/movie must NOT be hit — we go straight to /movie/:id."""
    with respx.mock(assert_all_called=False) as mock:
        search_route = mock.get("https://api.themoviedb.org/3/search/movie").respond(
            200, json={"results": []}
        )
        mock.get("https://api.themoviedb.org/3/movie/27205").respond(
            200,
            json={
                "id": 27205,
                "title": "Inception",
                "release_date": "2010-07-15",
            },
        )
        mock.get("https://api.themoviedb.org/3/movie/27205/external_ids").respond(
            200, json=tmdb_movie_external_ids
        )
        mock.get("https://vidfast.pro/movie/27205").respond(200, html=vidfast_ok_html)

        resp = await client.post("/resolve", json={"tmdb_id": 27205, "type": "movie"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stream_url"] == "https://vidfast.pro/movie/27205"
    assert body["tmdb_id"] == 27205
    assert search_route.call_count == 0  # skipped the search


async def test_resolve_series_by_tmdb_id(
    client: httpx.AsyncClient,
    tmdb_tv_external_ids: dict[str, Any],
    tmdb_tv_season_payload: dict[str, Any],
    vidfast_ok_html: str,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/tv/48891").respond(
            200,
            json={"id": 48891, "name": "Brooklyn Nine-Nine", "first_air_date": "2013-09-17"},
        )
        mock.get("https://api.themoviedb.org/3/tv/48891/season/3").respond(
            200, json=tmdb_tv_season_payload
        )
        mock.get("https://api.themoviedb.org/3/tv/48891/external_ids").respond(
            200, json=tmdb_tv_external_ids
        )
        mock.get("https://vidfast.pro/tv/48891/3/1").respond(200, html=vidfast_ok_html)

        resp = await client.post(
            "/resolve",
            json={"tmdb_id": 48891, "type": "series", "season": 3, "episode": 1},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stream_url"] == "https://vidfast.pro/tv/48891/3/1?next-ep=2"
    assert body["tmdb_id"] == 48891


async def test_resolve_by_invalid_tmdb_id_returns_title_not_found(
    client: httpx.AsyncClient,
) -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.themoviedb.org/3/movie/999999999").respond(404, json={})

        resp = await client.post(
            "/resolve",
            json={"tmdb_id": 999999999, "type": "movie"},
        )

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "TITLE_NOT_FOUND"


async def test_resolve_requires_title_or_tmdb_id(client: httpx.AsyncClient) -> None:
    resp = await client.post("/resolve", json={"type": "movie"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"


async def test_validation_error_on_missing_season(client: httpx.AsyncClient) -> None:
    resp = await client.post("/resolve", json={"title": "Brooklyn Nine-Nine", "type": "series"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"


async def test_request_id_is_echoed(client: httpx.AsyncClient) -> None:
    rid = "test-id-1234"
    resp = await client.get("/healthz", headers={"X-Request-ID": rid})
    assert resp.headers["X-Request-ID"] == rid


async def test_unsafe_request_id_is_replaced(client: httpx.AsyncClient) -> None:
    bad_rid = "weird\r\ninjection: yes"
    resp = await client.get("/healthz", headers={"X-Request-ID": bad_rid})
    assert resp.headers["X-Request-ID"] != bad_rid
    assert len(resp.headers["X-Request-ID"]) > 0
