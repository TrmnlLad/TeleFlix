import { tmdbGet } from "./client";
import type {
  TmdbMovieResult,
  TmdbPaginatedResults,
  TmdbTvResult,
} from "./types";

export function getTrendingMovies(window: "day" | "week" = "week", signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>(`/trending/movie/${window}`, undefined, signal);
}

export function getTrendingTv(window: "day" | "week" = "week", signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbTvResult>>(`/trending/tv/${window}`, undefined, signal);
}

export function getTopRatedMovies(signal?: AbortSignal) {
  return tmdbGet<TmdbPaginatedResults<TmdbMovieResult>>("/movie/top_rated", undefined, signal);
}
