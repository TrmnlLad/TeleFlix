import { tmdbGet } from "./client";
import type {
  TmdbExternalIds,
  TmdbMovieDetail,
  TmdbSeasonDetail,
  TmdbTvDetail,
} from "./types";

export function getMovie(tmdbId: number, signal?: AbortSignal) {
  return tmdbGet<TmdbMovieDetail>(`/movie/${tmdbId}`, undefined, signal);
}

export function getTv(tmdbId: number, signal?: AbortSignal) {
  return tmdbGet<TmdbTvDetail>(`/tv/${tmdbId}`, undefined, signal);
}

export function getMovieExternalIds(tmdbId: number, signal?: AbortSignal) {
  return tmdbGet<TmdbExternalIds>(`/movie/${tmdbId}/external_ids`, undefined, signal);
}

export function getTvExternalIds(tmdbId: number, signal?: AbortSignal) {
  return tmdbGet<TmdbExternalIds>(`/tv/${tmdbId}/external_ids`, undefined, signal);
}

export function getSeason(tmdbId: number, seasonNumber: number, signal?: AbortSignal) {
  return tmdbGet<TmdbSeasonDetail>(`/tv/${tmdbId}/season/${seasonNumber}`, undefined, signal);
}
