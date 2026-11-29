import { tmdbGet } from "./client";
import type {
  TmdbMovieResult,
  TmdbPaginatedResults,
  TmdbTvResult,
} from "./types";

// CDN cache-key buster lives in client.ts now — applied to ALL tmdbGet
// calls globally so we don't have to chase which endpoints TMDB's edge
// is currently mis-encoding. These functions stay clean.
export function getTrendingMovies(window: "day" | "week" = "week", signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(`/trending/movie/${window}`, undefined, signal);
}

export function getTrendingTv(window: "day" | "week" = "week", signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(`/trending/tv/${window}`, undefined, signal);
}

export function getTopRatedMovies(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>("/movie/top_rated", undefined, signal);
}
