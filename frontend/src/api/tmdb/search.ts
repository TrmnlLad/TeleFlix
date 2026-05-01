import { tmdbGet } from "./client";
import type { TmdbMovieResult, TmdbPaginatedResults, TmdbTvResult } from "./types";

export function searchMovies(query: string, year?: number, signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(
    "/search/movie",
    { query, include_adult: "false", year },
    signal
  );
}

export function searchTv(query: string, year?: number, signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(
    "/search/tv",
    { query, include_adult: "false", first_air_date_year: year },
    signal
  );
}
