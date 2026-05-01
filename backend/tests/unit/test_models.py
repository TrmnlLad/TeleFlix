"""Pydantic model validation tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.api import ResolveRequest, ResolveResponse


def test_movie_request_minimal() -> None:
    req = ResolveRequest(title="Inception", type="movie")
    assert req.year is None
    assert req.season is None


def test_movie_request_by_tmdb_id() -> None:
    req = ResolveRequest(tmdb_id=27205, type="movie")
    assert req.title is None
    assert req.tmdb_id == 27205


def test_request_requires_title_or_tmdb_id() -> None:
    with pytest.raises(ValidationError):
        ResolveRequest(type="movie")


def test_request_accepts_both_title_and_tmdb_id() -> None:
    req = ResolveRequest(title="Inception", tmdb_id=27205, type="movie")
    assert req.title == "Inception" and req.tmdb_id == 27205


def test_series_request_requires_season_and_episode() -> None:
    with pytest.raises(ValidationError):
        ResolveRequest(title="Brooklyn Nine-Nine", type="series")


def test_movie_request_rejects_season() -> None:
    with pytest.raises(ValidationError):
        ResolveRequest(title="Inception", type="movie", season=1)


def test_series_request_full() -> None:
    req = ResolveRequest(
        title="Brooklyn Nine-Nine",
        type="series",
        season=3,
        episode=1,
        year=2013,
    )
    assert req.season == 3 and req.episode == 1


def test_response_imdb_id_pattern() -> None:
    with pytest.raises(ValidationError):
        ResolveResponse(
            stream_url="https://example.com",
            imdb_id="not-an-id",
            tmdb_id=1,
            canonical_title="X",
            type="movie",
            resolved_at="2026-01-01T00:00:00Z",
            ttl_seconds=60,
        )


def test_title_is_stripped() -> None:
    req = ResolveRequest(title="  Inception  ", type="movie")
    assert req.title == "Inception"


def test_year_bounds() -> None:
    with pytest.raises(ValidationError):
        ResolveRequest(title="Old", type="movie", year=1800)
    with pytest.raises(ValidationError):
        ResolveRequest(title="Future", type="movie", year=2200)
