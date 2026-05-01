import { env } from "@/lib/env";

const BASE = "https://api.themoviedb.org/3";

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
