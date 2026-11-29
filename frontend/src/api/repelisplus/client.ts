// Repelisplus second-source client. Used by cuevana-watch-page.tsx
// as a fallback when cuevana3 returns empty embeds for a title.

import { apiUrl } from "@/lib/api-base";
import { apiFetch } from "@/lib/api-fetch";

import type {
  RepelisplusEmbedsResponse,
  RepelisplusResolveResponse,
} from "./types";

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const r = await apiFetch(apiUrl(path), { signal });
  if (!r.ok) {
    throw new Error(`repelisplus upstream ${r.status} on ${path}`);
  }
  return (await r.json()) as T;
}

interface DiscoverOpts {
  title: string;
  type: "movie" | "series";
  season?: number;
  episode?: number;
  year?: number;
}

function qs(o: DiscoverOpts): string {
  const p = new URLSearchParams();
  p.set("title", o.title);
  p.set("type", o.type);
  if (o.season != null) p.set("season", String(o.season));
  if (o.episode != null) p.set("episode", String(o.episode));
  if (o.year != null) p.set("year", String(o.year));
  return p.toString();
}

export function repelisplusEmbed(
  opts: DiscoverOpts,
  signal?: AbortSignal,
): Promise<RepelisplusEmbedsResponse> {
  return getJson(`/repelisplus/embed?${qs(opts)}`, signal);
}

export function repelisplusResolve(
  opts: DiscoverOpts,
  signal?: AbortSignal,
): Promise<RepelisplusResolveResponse> {
  return getJson(`/repelisplus/resolve?${qs(opts)}`, signal);
}
