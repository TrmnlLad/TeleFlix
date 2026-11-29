// GPU Lab data: capabilities, live stats (polled), sessions, latest benchmark.
//
// The backend returns loosely-typed dicts for the telemetry endpoints (their
// shape depends on the hardware), so the interfaces below are the contract
// the page relies on, kept next to the hooks that read it.

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import type { components } from "@/api/teleflix/schema";

export type Session = components["schemas"]["SessionOut"];
export type SessionCreate = components["schemas"]["SessionCreate"];

export interface Gpu {
  index: number;
  name: string;
  driver: string;
  util_percent: number | null;
  encoder_percent: number | null;
  decoder_percent: number | null;
  memory_used_mib: number | null;
  memory_total_mib: number | null;
  temperature_c: number | null;
  power_w: number | null;
  encoder_sessions: number | null;
}

export interface Host {
  cpu_percent: number;
  cpu_count: number;
  memory_used_mib: number;
  memory_total_mib: number;
}

export interface NodeStats {
  name: string;
  reachable: boolean;
  error?: string;
  gpus?: Gpu[];
  host?: Host;
  sessions?: Session[];
  totals?: {
    active: number;
    active_gpu: number;
    active_cpu: number;
    transcode_cpu_percent: number;
    aggregate_fps: number;
  };
}

export interface Stats extends NodeStats {
  at: number;
  nodes: NodeStats[];
}

export interface EncoderStatus {
  name: string;
  family: "nvenc" | "videotoolbox" | "cpu";
  codec: "h264" | "hevc" | "av1";
  compiled: boolean;
  working: boolean;
  cuda_filters: boolean;
  test_ms: number | null;
  error: string | null;
}

export interface Capabilities {
  ffmpeg: string | null;
  ffmpeg_version: string | null;
  encoders: EncoderStatus[];
  gpu_encoding: boolean;
  gpus: Gpu[];
  max_sessions: number;
  media_library: boolean;
  remote: null | {
    name: string;
    url: string;
    reachable: boolean;
    error?: string;
    capabilities?: Omit<Capabilities, "remote">;
  };
}

export interface BenchStep {
  streams: number;
  passed: boolean;
  reason: string;
  min_rate: number;
  system_cpu_percent: number;
  ffmpeg_cpu_percent: number;
  gpu_util_percent: number | null;
  encoder_util_percent: number | null;
  vram_used_mib: number | null;
  gpu_power_w: number | null;
}

export interface BenchResult {
  encoder: string;
  family: string;
  pipeline: string;
  uncapped_fps: number | null;
  max_streams: number;
  limited_by: string;
  steps: BenchStep[];
}

export interface BenchReport {
  finished_at: string;
  ladder: string;
  headline: string | null;
  node?: string;
  machine: { cpu: string; gpus: { name: string; vram_mib: number }[]; os: string };
  results: BenchResult[];
}

export function useCapabilities() {
  return useQuery({
    queryKey: ["lab", "capabilities"],
    queryFn: async () =>
      (await unwrapOrThrow(await apiClient.GET("/transcode/capabilities", {}))) as unknown as Capabilities,
    staleTime: 60_000,
  });
}

export function useStats() {
  return useQuery({
    queryKey: ["lab", "stats"],
    queryFn: async () =>
      (await unwrapOrThrow(await apiClient.GET("/transcode/stats", {}))) as unknown as Stats,
    refetchInterval: 2_000,
  });
}

export function useBenchmark() {
  return useQuery({
    queryKey: ["lab", "benchmark"],
    queryFn: async () => {
      const r = await apiClient.GET("/transcode/benchmarks/latest", {});
      if (r.response.status === 404) return null;
      return (await unwrapOrThrow(r)) as unknown as BenchReport;
    },
    staleTime: 30_000,
  });
}

export function useStartSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (body: SessionCreate) =>
      unwrapOrThrow(await apiClient.POST("/transcode/sessions", { body })),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["lab", "stats"] }),
  });
}

export function useStopSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) =>
      unwrapOrThrow(
        await apiClient.DELETE("/transcode/sessions/{session_id}", {
          params: { path: { session_id: id } },
        }),
      ),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["lab", "stats"] }),
  });
}

/** Every live session across this server and its GPU worker. */
export function activeSessions(stats: Stats | undefined): Session[] {
  if (!stats) return [];
  return stats.nodes
    .flatMap((n) => n.sessions ?? [])
    .filter((s) => s.status === "starting" || s.status === "running");
}
