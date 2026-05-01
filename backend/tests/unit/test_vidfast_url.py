"""Pure-function tests for the VidFast URL builder."""

from __future__ import annotations

import pytest

from app.errors import ValidationError
from app.resolvers.vidfast import build_url


def test_movie_url() -> None:
    assert build_url(tmdb_id=550, type="movie") == "https://vidfast.pro/movie/550"


def test_movie_rejects_season_episode() -> None:
    with pytest.raises(ValidationError):
        build_url(tmdb_id=550, type="movie", season=1, episode=1)


def test_series_url() -> None:
    assert (
        build_url(tmdb_id=48891, type="series", season=3, episode=1)
        == "https://vidfast.pro/tv/48891/3/1"
    )


def test_series_with_next_ep_hint() -> None:
    url = build_url(tmdb_id=48891, type="series", season=3, episode=1, next_episode_hint=2)
    assert url == "https://vidfast.pro/tv/48891/3/1?next-ep=2"


def test_series_next_ep_ignored_when_not_greater() -> None:
    url = build_url(tmdb_id=48891, type="series", season=3, episode=5, next_episode_hint=5)
    assert url == "https://vidfast.pro/tv/48891/3/5"


def test_series_requires_season_episode() -> None:
    with pytest.raises(ValidationError):
        build_url(tmdb_id=48891, type="series")


def test_series_rejects_zero_indices() -> None:
    with pytest.raises(ValidationError):
        build_url(tmdb_id=48891, type="series", season=0, episode=1)
