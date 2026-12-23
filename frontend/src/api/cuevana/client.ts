// Cuevana3 (Spanish VOD) client — fetch wrappers around the backend's
// /cuevana/* proxy routes. Keeps the frontend isolated from cuevana3's
// schema quirks and lets us swap the upstream if needed.

import { apiUrl } from "@/lib/api-base";
import { apiFetch } from "@/lib/api-fetch";

import type {
  CuevanaEmbedResponse,
  CuevanaEpisodesResponse,
  CuevanaListResponse,
  CuevanaResolveResponse,
  CuevanaSearchResponse,
  SecondSourceEpisodesResponse,
} from "./types";

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const r = await apiFetch(apiUrl(path), { signal });
  if (!r.ok) {
    throw new Error(`cuevana upstream ${r.status} on ${path}`);
  }
  return (await r.json()) as T;
}

// A resolve can outlast Cloudflare's 100s request limit, so the backend
// answers 202 after ~80s while extraction keeps running; asking again joins
// the same extraction. Five rounds is ~6.5 min, past the backend's worst case.
const RESOLVE_MAX_ROUNDS = 5;

async function getResolveJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  for (let round = 0; round < RESOLVE_MAX_ROUNDS; round++) {
    const r = await apiFetch(apiUrl(path), { signal });
    if (r.status === 202) continue;
    if (!r.ok) throw new Error(`cuevana upstream ${r.status} on ${path}`);
    return (await r.json()) as T;
  }
  throw new Error(`cuevana resolve still pending after ${RESOLVE_MAX_ROUNDS} rounds on ${path}`);
}

export function cuevanaSearch(
  q: string,
  signal?: AbortSignal,
): Promise<CuevanaSearchResponse> {
  return getJson(`/cuevana/search?q=${encodeURIComponent(q)}`, signal);
}

export function cuevanaTrending(
  page = 1,
  signal?: AbortSignal,
): Promise<CuevanaListResponse> {
  return getJson(`/cuevana/trending?page=${page}`, signal);
}

export function cuevanaMovies(
  page = 1,
  signal?: AbortSignal,
): Promise<CuevanaListResponse> {
  return getJson(`/cuevana/movies?page=${page}`, signal);
}

export function cuevanaSeries(
  page = 1,
  signal?: AbortSignal,
): Promise<CuevanaListResponse> {
  return getJson(`/cuevana/series?page=${page}`, signal);
}

export function cuevanaEpisodes(
  postId: number,
  signal?: AbortSignal,
): Promise<CuevanaEpisodesResponse> {
  return getJson(`/cuevana/title/${postId}/episodes`, signal);
}

/** Season/episode index from pelisplushd — the alternative source.
 *
 * cuevana3's index is incomplete for some series: "La familia P. Luche" lists
 * 11 episodes there with large gaps (S1 has only 3, 6, 9, 28, 32, 35, 38)
 * versus 81 complete here. The detail page offers both and lets the user pick.
 *
 * Keyed by TITLE, not postId — the second source has its own slugs, so it is
 * looked up by name rather than by cuevana's id.
 */
export function secondSourceEpisodes(
  title: string,
  signal?: AbortSignal,
): Promise<SecondSourceEpisodesResponse> {
  return getJson(
    `/repelisplus/episodes?title=${encodeURIComponent(title)}`,
    signal,
  );
}

export function cuevanaEmbed(
  postId: number,
  opts: { path?: string; lang?: string } = {},
  signal?: AbortSignal,
): Promise<CuevanaEmbedResponse> {
  const params = new URLSearchParams();
  if (opts.path) params.set("path", opts.path);
  if (opts.lang) params.set("lang", opts.lang);
  const qs = params.toString();
  return getJson(
    `/cuevana/title/${postId}/embed${qs ? `?${qs}` : ""}`,
    signal,
  );
}

/**
 * Per-episode embed for a series. cuevana's series-level /player endpoint
 * returns STALE S01E01 URLs (often 404); this endpoint hits cuevana's
 * /episode/{id}/{season}/{episode} which returns fresh per-episode URLs.
 */
export function cuevanaEpisodeEmbed(
  postId: number,
  season: number,
  episode: number,
  opts: { path?: string; lang?: string } = {},
  signal?: AbortSignal,
): Promise<CuevanaEmbedResponse> {
  const params = new URLSearchParams();
  if (opts.path) params.set("path", opts.path);
  if (opts.lang) params.set("lang", opts.lang);
  const qs = params.toString();
  return getJson(
    `/cuevana/title/${postId}/episode/${season}/${episode}/embed${qs ? `?${qs}` : ""}`,
    signal,
  );
}

type ResolveOpts = {
  lang?: string;
  preferred?: string;
  path?: string;
  /** Display title — used by backend to search repelisplus.buzz
   * fallback when cuevana has no embeds for the title/episode. */
  title?: string;
  /** Release year — disambiguates repelisplus search hits. */
  year?: number;
};

function buildResolveQuery(opts: ResolveOpts): string {
  const params = new URLSearchParams();
  if (opts.lang) params.set("lang", opts.lang);
  if (opts.preferred) params.set("preferred", opts.preferred);
  if (opts.path) params.set("path", opts.path);
  if (opts.title) params.set("title", opts.title);
  if (typeof opts.year === "number") params.set("year", String(opts.year));
  const qs = params.toString();
  return qs ? `?${qs}` : "";
}

/** Ad-free movie playback. Extracts via cuevana; if cuevana has no
 * embeds, the backend falls back to repelisplus.buzz (set `title`
 * + `year` to enable the fallback search). */
export function cuevanaResolve(
  postId: number,
  opts: ResolveOpts = {},
  signal?: AbortSignal,
): Promise<CuevanaResolveResponse> {
  return getResolveJson(
    `/cuevana/title/${postId}/resolve${buildResolveQuery(opts)}`,
    signal,
  );
}

/** Ad-free series-episode playback (with repelisplus fallback). */
export function cuevanaEpisodeResolve(
  postId: number,
  season: number,
  episode: number,
  opts: ResolveOpts = {},
  signal?: AbortSignal,
): Promise<CuevanaResolveResponse> {
  return getResolveJson(
    `/cuevana/title/${postId}/episode/${season}/${episode}/resolve${buildResolveQuery(opts)}`,
    signal,
  );
}
