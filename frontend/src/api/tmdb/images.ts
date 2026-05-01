// Plain TMDB image-URL helpers — no Next.js Image, no proxy.

const IMG_BASE = "https://image.tmdb.org/t/p";

export type PosterSize = "w154" | "w185" | "w342" | "w500" | "w780" | "original";
export type BackdropSize = "w300" | "w780" | "w1280" | "original";
export type StillSize = "w92" | "w185" | "w300" | "original";

export function tmdbImageUrl(
  path: string | null | undefined,
  size: PosterSize | BackdropSize | StillSize
): string | undefined {
  if (!path) return undefined;
  return `${IMG_BASE}/${size}${path}`;
}

export function posterUrl(path: string | null | undefined, size: PosterSize = "w342") {
  return tmdbImageUrl(path, size);
}

export function backdropUrl(path: string | null | undefined, size: BackdropSize = "w1280") {
  return tmdbImageUrl(path, size);
}

export function stillUrl(path: string | null | undefined, size: StillSize = "w300") {
  return tmdbImageUrl(path, size);
}
