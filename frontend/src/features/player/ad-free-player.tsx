// The ad-free HLS player with a "Standard | GPU" switch.
//
// Standard plays the proxied stream directly (HlsPlayer). GPU asks the
// backend for a VOD transcode session (NVENC, on this server or the remote
// GPU worker), plays its ABR output in GpuPlayer, and stops the session when
// the viewer leaves. The choice is remembered per browser.

import { useEffect, useRef, useState, type ReactNode } from "react";
import { BoltIcon } from "@heroicons/react/24/solid";

import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import { useCapabilities, type Capabilities, type Session } from "@/features/lab/api";
import { GpuPlayer } from "@/features/player/gpu-player";
import { HlsPlayer } from "@/features/player/hls-player";
import { apiUrl } from "@/lib/api-base";
import { cn } from "@/lib/cn";

const MODE_KEY = "teleflix-adfree-mode";

/** The NVENC-capable GPU this server can use, or null. */
export function gpuName(caps: Capabilities | undefined): string | null {
  if (!caps) return null;
  const nvenc = (encs: Capabilities["encoders"] | undefined) =>
    (encs ?? []).some((e) => e.working && e.family === "nvenc");
  if (nvenc(caps.encoders)) return caps.gpus[0]?.name.replace(/^NVIDIA\s+/, "") ?? "NVIDIA GPU";
  const r = caps.remote;
  if (r?.reachable && nvenc(r.capabilities?.encoders)) {
    return (r.capabilities?.gpus?.[0]?.name ?? r.name).replace(/^NVIDIA\s+(GeForce\s+)?/, "");
  }
  return null;
}

function readMode(): "standard" | "gpu" {
  try {
    return localStorage.getItem(MODE_KEY) === "gpu" ? "gpu" : "standard";
  } catch {
    return "standard";
  }
}

export function AdFreeStream({
  streamUrl,
  title,
  onRefreshSource,
  isRefreshing,
}: {
  /** Backend path of the ad-free master playlist, e.g. /cuevana/stream/<id>/playlist.m3u8 */
  streamUrl: string;
  title: string;
  onRefreshSource?: () => void;
  isRefreshing?: boolean;
}): ReactNode {
  const caps = useCapabilities();
  const gpu = gpuName(caps.data);
  const [mode, setMode] = useState(readMode);
  const useGpu = mode === "gpu" && !!gpu;

  const choose = (m: "standard" | "gpu") => {
    setMode(m);
    try {
      localStorage.setItem(MODE_KEY, m);
    } catch {
      /* private mode */
    }
  };

  return (
    <div className="space-y-2">
      {gpu && (
        <div className="flex items-center gap-2">
          <div className="inline-flex rounded-lg border border-bg-3 bg-bg-2 p-0.5 text-xs font-medium">
            <button
              type="button"
              onClick={() => choose("standard")}
              className={cn(
                "rounded-md px-2.5 py-1 transition",
                !useGpu ? "bg-bg-3 text-text-1" : "text-text-3 hover:text-text-1",
              )}
            >
              Standard
            </button>
            <button
              type="button"
              onClick={() => choose("gpu")}
              className={cn(
                "inline-flex items-center gap-1 rounded-md px-2.5 py-1 transition",
                useGpu ? "bg-[#76b900] text-black" : "text-text-3 hover:text-text-1",
              )}
            >
              <BoltIcon className="h-3.5 w-3.5" />
              {gpu}
            </button>
          </div>
          {useGpu && (
            <span className="hidden text-[11px] text-text-4 sm:inline">
              Re-encoded live with NVENC · adaptive 1080p / 720p / 480p · press <kbd className="font-mono">i</kbd> for stats
            </span>
          )}
        </div>
      )}
      {useGpu ? (
        <GpuStream key={streamUrl} streamUrl={streamUrl} title={title} gpu={gpu} onFallback={() => choose("standard")} />
      ) : (
        <HlsPlayer
          key={streamUrl}
          m3u8Url={apiUrl(streamUrl)}
          title={title}
          onRefreshSource={onRefreshSource}
          isRefreshing={isRefreshing}
        />
      )}
    </div>
  );
}

type Phase = { kind: "starting" } | { kind: "ready"; session: Session } | { kind: "error"; message: string };

function GpuStream({
  streamUrl,
  title,
  gpu,
  onFallback,
}: {
  streamUrl: string;
  title: string;
  gpu: string;
  onFallback: () => void;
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

  if (phase.kind === "error") {
    return (
      <div className="grid aspect-video place-items-center rounded-lg bg-black p-6 text-center">
        <div>
          <div className="text-sm text-red-300">The GPU couldn't start this stream.</div>
          <div className="mt-1 max-w-md text-xs text-text-4">{phase.message}</div>
          <button
            type="button"
            onClick={onFallback}
            className="mt-4 rounded-md bg-bg-3 px-3 py-1.5 text-xs text-text-1 hover:bg-bg-2"
          >
            Use the standard player
          </button>
        </div>
      </div>
    );
  }
  if (phase.kind === "starting" || phase.session.status === "starting") {
    return (
      <div className="grid aspect-video place-items-center rounded-lg bg-black">
        <div className="flex flex-col items-center gap-3 text-sm text-text-3">
          <div className="h-12 w-12 animate-spin rounded-full border-4 border-white/15 border-t-[#76b900]" />
          <span>
            Spinning up <span className="font-semibold text-[#9be000]">{gpu}</span> · NVENC
          </span>
        </div>
      </div>
    );
  }
  return (
    <GpuPlayer
      src={apiUrl(phase.session.playlist)}
      session={phase.session}
      sourceDuration={duration}
      title={title}
      gpuName={gpu}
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
