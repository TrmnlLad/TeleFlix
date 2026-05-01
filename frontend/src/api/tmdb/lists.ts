// Per-type catalog list endpoints. Trending lives in trending.ts; this file
// covers the rest of the standard TMDB lists used by /movies and /tv pages.

import { tmdbGet } from "./client";
import type {
  TmdbMovieResult,
  TmdbPaginatedResults,
  TmdbTvResult,
} from "./types";

// ---- Movies ----

export function getPopularMovies(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(
    "/movie/popular",
    undefined,
    signal,
  );
}

export function getNowPlayingMovies(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(
    "/movie/now_playing",
    undefined,
    signal,
  );
}

export function getUpcomingMovies(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(
    "/movie/upcoming",
    undefined,
    signal,
  );
}

// ---- TV ----

export function getPopularTv(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(
    "/tv/popular",
    undefined,
    signal,
  );
}

export function getTopRatedTv(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(
    "/tv/top_rated",
    undefined,
    signal,
  );
}

export function getOnTheAirTv(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(
    "/tv/on_the_air",
    undefined,
    signal,
  );
}

export function getAiringTodayTv(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(
    "/tv/airing_today",
    undefined,
    signal,
  );
}
