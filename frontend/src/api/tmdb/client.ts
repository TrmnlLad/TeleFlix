import { env } from "@/lib/env";

const BASE = "https://api.themoviedb.org/3";

// CDN-cache-key buster. TMDB's edge CDN intermittently serves
// DOUBLE-GZIPPED responses on certain cache keys — `Content-Encoding:
// gzip` is set but the body is gzipped twice. The browser's fetch()
// decompresses once and our `.json()` call then chokes on what's still
// gzip-magic bytes (0x1f 0x8b), so the consuming row renders "couldn't
// load this row." Which endpoints are affected shifts hour to hour
// (observed 2026-05-19): /trending/movie/{window}, /trending/tv/{window},
// /movie/popular, /movie/now_playing, /movie/upcoming, /tv/top_rated,
// /tv/on_the_air have all been double-gzipped on the param-less cache
// key at various points; /movie/top_rated, /tv/popular,
// /tv/airing_today have stayed clean. The pattern is: the broken cache
// entry is bound to the canonical URL — adding ANY harmless uncached
// query param shifts the request to a different CDN cache slot that's
// correctly single-gzipped.
//
// `_` is the conventional "throwaway / ignored param" name in web
// conventions and isn't a documented TMDB parameter, so TMDB ignores
// it upstream (returns the same data) but the CDN treats `_=1` as a
// fresh cache key. Applied globally here so EVERY tmdbGet call is
// resilient — much better than patching individual functions as TMDB's
// CDN config drifts. Harmless no-op if/when TMDB ever fixes their
// CDN; remove this line then.
const CDN_BUST_KEY = "_";
const CDN_BUST_VALUE = "1";

export class TmdbError extends Error {
  constructor(
    public readonly status: number,
    public readonly body: string
  ) {
    super(`TMDB ${status}: ${body.slice(0, 200)}`);
    this.name = "TmdbError";
  }
}

export async function tmdbGet<T>(
  path: string,
  params?: Record<string, string | number | boolean | undefined>,
  signal?: AbortSignal
): Promise<T> {
  const url = new URL(`${BASE}${path}`);
  if (params) {
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null) url.searchParams.set(k, String(v));
    }
  }
  url.searchParams.set(CDN_BUST_KEY, CDN_BUST_VALUE);
  const res = await fetch(url, {
    headers: {
      Authorization: `Bearer ${env.VITE_TMDB_TOKEN}`,
      Accept: "application/json",
    },
    signal,
  });
  if (!res.ok) {
    throw new TmdbError(res.status, await res.text());
  }
  return res.json() as Promise<T>;
}
