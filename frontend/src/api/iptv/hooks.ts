// IPTV TanStack Query hooks. staleTime aligns with backend cache TTLs (§5.5).

import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiClient, unwrapOrThrow, type components } from "./client";
import { apiUrl } from "@/lib/api-base";
import { apiFetch } from "@/lib/api-fetch";

export type ChannelProbeStatus = "live" | "down" | "unknown";

export interface ChannelProbeEntry {
  status: ChannelProbeStatus;
  checked_at: number;
}

export type ChannelProbeMap = Record<string, ChannelProbeEntry>;

export type AuthInfo = components["schemas"]["AuthInfo"];
export type Category = components["schemas"]["Category"];
export type LiveChannel = components["schemas"]["LiveChannel"];
export type EpgProgram = components["schemas"]["Program"];
export type EpgNowEnvelope = components["schemas"]["NowEnvelope"];
export type EpgListEnvelope = components["schemas"]["ListEnvelope"];
export type EpgHealth = components["schemas"]["EpgHealthResponse"];

export function useIptvAuth() {
  return useQuery<AuthInfo>({
    queryKey: ["iptv", "auth"],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(await apiClient.GET("/iptv/auth", { signal })),
    staleTime: 5 * 60_000,
  });
}

export function useLiveCategories() {
  return useQuery<Category[]>({
    queryKey: ["iptv", "categories", "live"],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(
        await apiClient.GET("/iptv/categories", {
          params: { query: { type: "live" } },
          signal,
        }),
      ),
    staleTime: 60 * 60_000,
  });
}

export function useLiveStreams(categoryId: string | null) {
  return useQuery<LiveChannel[]>({
    queryKey: ["iptv", "live", categoryId],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(
        await apiClient.GET("/iptv/live", {
          params: { query: { category_id: categoryId! } },
          signal,
        }),
      ),
    staleTime: 30 * 60_000,
    enabled: !!categoryId,
  });
}

export function useFeaturedLive(limit = 12) {
  return useQuery<LiveChannel[]>({
    queryKey: ["iptv", "featured", limit],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(
        await apiClient.GET("/iptv/featured", { params: { query: { limit } }, signal }),
      ),
    staleTime: 30 * 60_000,
  });
}


// ----- EPG -----

/** Now-playing programme on a channel. Refreshes every 5 min — programmes
 * roll over slowly and the backend caches each lookup for 60s anyway. */
export function useEpgNow(streamId: number | null | undefined) {
  return useQuery<EpgNowEnvelope>({
    queryKey: ["iptv", "epg", "now", streamId],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(
        await apiClient.GET("/iptv/epg/now", {
          params: { query: { stream_id: streamId! } },
          signal,
        }),
      ),
    enabled: !!streamId,
    staleTime: 5 * 60_000,
    refetchInterval: 5 * 60_000,
  });
}

/** Now + next-N programmes for the watch page schedule strip. */
export function useEpgNowNext(streamId: number | null | undefined, limit = 4) {
  return useQuery<EpgListEnvelope>({
    queryKey: ["iptv", "epg", "now-next", streamId, limit],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(
        await apiClient.GET("/iptv/epg/now-next", {
          params: { query: { stream_id: streamId!, limit } },
          signal,
        }),
      ),
    enabled: !!streamId,
    staleTime: 60_000,
  });
}

// ----- Channel status (slot-free pre-click availability probes) -----

/** Pre-click availability for the given stream ids. Backend hits the upstream
 * auth host with a 302-only probe (no slot consumption) and caches per-id for
 * 30 min. Concurrency is capped server-side. Empty `streamIds` short-circuits.
 */
export function useChannelStatuses(streamIds: number[]) {
  // Stable cache key — sort so order doesn't churn the queryKey.
  const sortedIds = useMemo(
    () => [...streamIds].sort((a, b) => a - b),
    [streamIds],
  );
  const csv = sortedIds.join(",");
  return useQuery<ChannelProbeMap>({
    queryKey: ["iptv", "status", csv],
    queryFn: async ({ signal }) => {
      if (!csv) return {};
      const r = await apiFetch(apiUrl(`/iptv/status?stream_ids=${csv}`), { signal });
      if (!r.ok) throw new Error(`status fetch failed: ${r.status}`);
      return (await r.json()) as ChannelProbeMap;
    },
    enabled: sortedIds.length > 0,
    staleTime: 5 * 60_000,
  });
}

export function useEpgHealth() {
  return useQuery<EpgHealth>({
    queryKey: ["iptv", "epg", "health"],
    queryFn: async ({ signal }) =>
      unwrapOrThrow(await apiClient.GET("/iptv/epg/health", { signal })),
    staleTime: 5 * 60_000,
  });
}
