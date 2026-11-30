// Ad-free playback, on the NVIDIA GPU whenever one is reachable.
//
// With an NVENC GPU (this server or the remote worker) the stream is
// re-encoded as a VOD transcode session and played in GpuPlayer; the session
// is stopped when the viewer leaves. With no GPU, or if the GPU session
// can't start, it falls back to playing the proxied stream directly
// (HlsPlayer) with no extra step for the viewer.

import { useEffect, useRef, useState, type ReactNode } from "react";

import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import { useCapabilities, type Capabilities, type Session } from "@/features/lab/api";
import { GpuPlayer } from "@/features/player/gpu-player";
import { HlsPlayer, type ServerOption } from "@/features/player/hls-player";
import { apiUrl } from "@/lib/api-base";
import { cn } from "@/lib/cn";

/** The NVENC-capable GPU this server can use, or null. */
export function gpuName(caps: Capabilities | undefined): string | null {
  if (!caps) return null;
  const nvenc = (encs: Capabilities["encoders"] | undefined) =>
    (encs ?? []).some((e) => e.working && e.family === "nvenc");
  if (nvenc(caps.encoders)) return caps.gpus[0]?.name.replace(/^NVIDIA\s+(GeForce\s+)?/, "") ?? "NVIDIA GPU";
  const r = caps.remote;
  if (r?.reachable && nvenc(r.capabilities?.encoders)) {
    return (r.capabilities?.gpus?.[0]?.name ?? r.name).replace(/^NVIDIA\s+(GeForce\s+)?/, "");
  }
  return null;
}

const ADFREE_KEY = "teleflix-adfree";

/** Ad-free is sticky: once on, every title starts ad-free until turned off. */
export function readAdFreePref(): boolean {
  try {
    return localStorage.getItem(ADFREE_KEY) === "1";
  } catch {
    return false;
  }
}

export function writeAdFreePref(on: boolean): void {
  try {
    if (on) localStorage.setItem(ADFREE_KEY, "1");
    else localStorage.removeItem(ADFREE_KEY);
  } catch {
    /* private mode */
  }
}

/** useState for "ad-free on", remembered across titles. */
export function useStickyAdFree(initial?: boolean): [boolean, (on: boolean) => void] {
  const [on, setOn] = useState(() => initial || readAdFreePref());
  return [
    on,
    (next: boolean) => {
      writeAdFreePref(next);
      setOn(next);
    },
  ];
}

/** The GPU name for labels ("RTX 5070"), or null while unknown / absent. */
export function useAdFreeGpu(): string | null {
  return gpuName(useCapabilities().data);
}

export function AdFreeStream({
  streamUrl,
  title,
  posterUrl,
  onRefreshSource,
  isRefreshing,
  servers,
  selectedServer,
  onServerChange,
}: {
  /** Backend path of the ad-free master playlist, e.g. /cuevana/stream/<id>/playlist.m3u8 */
  streamUrl: string;
  title: string;
  posterUrl?: string;
  onRefreshSource?: () => void;
  isRefreshing?: boolean;
  servers?: ServerOption[];
  selectedServer?: string;
  onServerChange?: (name: string) => void;
}): ReactNode {
  const caps = useCapabilities();
  const gpu = gpuName(caps.data);
  // Which stream the GPU failed on; switching streams gives it another go.
  const [gpuFailedOn, setGpuFailedOn] = useState<string | null>(null);
  // Where the GPU player was, so the fallback picks up mid-episode.
  const position = useRef(0);

  if (caps.isLoading) return <Starting label="Connecting to the GPU" />;
  if (gpu && gpuFailedOn !== streamUrl) {
    return (
      <div className="space-y-2">
        {servers && servers.length > 1 && onServerChange && (
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="text-text-4">Server</span>
            {servers.map((s) => (
              <button
                key={s.name}
                type="button"
                onClick={() => onServerChange(s.name)}
                className={cn(
                  "rounded-md px-2 py-0.5 transition",
                  s.name === selectedServer ? "bg-bg-3 text-text-1" : "text-text-3 hover:bg-bg-2 hover:text-text-1",
                )}
              >
                {s.label || s.name}
              </button>
            ))}
          </div>
        )}
        <GpuStream
          key={streamUrl}
          streamUrl={streamUrl}
          title={title}
          gpu={gpu}
          onFail={() => setGpuFailedOn(streamUrl)}
          onPosition={(t) => (position.current = t)}
        />
      </div>
    );
  }
  return (
    <HlsPlayer
      key={streamUrl}
      m3u8Url={apiUrl(streamUrl)}
      title={title}
      posterUrl={posterUrl}
      onRefreshSource={onRefreshSource}
      isRefreshing={isRefreshing}
      servers={servers}
      selectedServer={selectedServer}
      onServerChange={onServerChange}
      startAt={gpuFailedOn === streamUrl ? position.current : undefined}
    />
  );
}

function Starting({ label, gpu }: { label: string; gpu?: string }) {
  return (
    <div className="grid aspect-video place-items-center rounded-lg bg-black">
      <div className="flex flex-col items-center gap-3 text-sm text-text-3">
        <div className="h-12 w-12 animate-spin rounded-full border-4 border-white/15 border-t-[#76b900]" />
        <span>
          {label}
          {gpu && <span className="font-semibold text-[#9be000]"> {gpu}</span>}
        </span>
      </div>
    </div>
  );
}

type Phase = { kind: "starting" } | { kind: "ready"; session: Session } | { kind: "error"; message: string };

function GpuStream({
  streamUrl,
  title,
  gpu,
  onFail,
  onPosition,
}: {
  streamUrl: string;
  title: string;
  gpu: string;
  onFail: () => void;
  onPosition: (seconds: number) => void;
}): ReactNode {
  const [phase, setPhase] = useState<Phase>({ kind: "starting" });
  const [duration, setDuration] = useState<number | null>(null);
  const sessionId = useRef<string | null>(null);

  // Start the session; stop it when the viewer leaves (or switches back).
  useEffect(() => {
    let cancelled = false;
    setPhase({ kind: "starting" });
    void (async () => {
      try {
        const s = await unwrapOrThrow(
          await apiClient.POST("/transcode/sessions", {
            body: {
              source: { kind: "url", url: streamUrl, vod: true, fps: 60, height: 1080 },
              ladder: "abr",
              encoder: "gpu",
              codec: "h264",
              node: "auto",
            },
          }),
        );
        if (cancelled) return void stopSession(s.id);
        sessionId.current = s.id;
        setPhase({ kind: "ready", session: s });
      } catch (e) {
        if (!cancelled) setPhase({ kind: "error", message: e instanceof Error ? e.message : String(e) });
      }
    })();
    const onUnload = () => sessionId.current && stopSession(sessionId.current);
    window.addEventListener("pagehide", onUnload);
    return () => {
      cancelled = true;
      window.removeEventListener("pagehide", onUnload);
      if (sessionId.current) stopSession(sessionId.current);
      sessionId.current = null;
    };
  }, [streamUrl]);

  // Live encoder numbers for the player's stats and progress.
  const id = phase.kind === "ready" ? phase.session.id : null;
  useEffect(() => {
    if (!id) return;
    const t = window.setInterval(async () => {
      try {
        const s = await unwrapOrThrow(
          await apiClient.GET("/transcode/sessions/{session_id}", { params: { path: { session_id: id } } }),
        );
        setPhase((p) => (p.kind === "ready" && p.session.id === id ? { kind: "ready", session: s } : p));
      } catch {
        /* transient; the player keeps going on what's encoded */
      }
    }, 2000);
    return () => window.clearInterval(t);
  }, [id]);

  // How long the original is, so the seek bar can show the encode filling up.
  useEffect(() => {
    let cancelled = false;
    void sourceDuration(apiUrl(streamUrl)).then((d) => !cancelled && setDuration(d));
    return () => {
      cancelled = true;
    };
  }, [streamUrl]);

  // Couldn't start on the GPU: fall back to the direct player, no dialog.
  const failed = phase.kind === "error" || (phase.kind === "ready" && phase.session.status === "failed");
  useEffect(() => {
    if (failed) onFail();
  }, [failed, onFail]);
  if (failed || phase.kind !== "ready" || phase.session.status === "starting") {
    return <Starting label="Starting on" gpu={gpu} />;
  }
  return (
    <GpuPlayer
      src={apiUrl(phase.session.playlist)}
      session={phase.session}
      sourceDuration={duration}
      title={title}
      gpuName={gpu}
      onPosition={onPosition}
    />
  );
}

function stopSession(id: string): void {
  // keepalive lets the DELETE outlive a closing tab.
  void fetch(apiUrl(`/transcode/sessions/${encodeURIComponent(id)}`), {
    method: "DELETE",
    keepalive: true,
    credentials: "same-origin",
  }).catch(() => undefined);
}

/** Sum of segment durations of the best variant of an HLS master playlist. */
async function sourceDuration(masterUrl: string): Promise<number | null> {
  try {
    let url = masterUrl;
    let text = await (await fetch(url, { credentials: "same-origin" })).text();
    if (text.includes("#EXT-X-STREAM-INF")) {
      const lines = text.split(/\r?\n/).map((l) => l.trim());
      let best: { bw: number; uri: string } | null = null;
      lines.forEach((l, i) => {
        const m = l.startsWith("#EXT-X-STREAM-INF") ? /BANDWIDTH=(\d+)/.exec(l) : null;
        const uri = m ? lines.slice(i + 1).find((u) => u && !u.startsWith("#")) : undefined;
        if (m && uri && (!best || Number(m[1]) > best.bw)) best = { bw: Number(m[1]), uri };
      });
      if (!best) return null;
      url = new URL((best as { uri: string }).uri, new URL(url, window.location.href)).toString();
      text = await (await fetch(url, { credentials: "same-origin" })).text();
    }
    let total = 0;
    for (const m of text.matchAll(/#EXTINF:([\d.]+)/g)) total += Number(m[1]);
    return total > 0 ? total : null;
  } catch {
    return null;
  }
}
