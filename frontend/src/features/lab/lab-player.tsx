// A live player for one transcode session, with its numbers on top.

import Hls from "hls.js";
import { useEffect, useRef, useState, type ReactNode } from "react";

import { cn } from "@/lib/cn";
import type { Session } from "@/features/lab/api";

export function LabPlayer({
  session,
  onStop,
  stopping,
}: {
  session: Session;
  onStop: () => void;
  stopping: boolean;
}): ReactNode {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [playerError, setPlayerError] = useState<string | null>(null);
  const playlist = session.playlist;
  // Attach only once the first segment exists: a player started earlier
  // burns its manifest retries on 404s and gives up for good.
  const live = session.status === "running";

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !live) return;
    setPlayerError(null);
    if (Hls.isSupported()) {
      const hls = new Hls({
        liveSyncDurationCount: 2,
        manifestLoadingMaxRetry: 10,
        manifestLoadingRetryDelay: 1000,
        levelLoadingMaxRetry: 10,
      });
      let recoveries = 0;
      hls.on(Hls.Events.ERROR, (_e, data) => {
        if (!data.fatal) return;
        if (recoveries < 5 && data.type === Hls.ErrorTypes.NETWORK_ERROR) {
          recoveries += 1;
          window.setTimeout(() => hls.startLoad(), 1500);
        } else if (recoveries < 5 && data.type === Hls.ErrorTypes.MEDIA_ERROR) {
          recoveries += 1;
          hls.recoverMediaError();
        } else {
          setPlayerError(data.details);
        }
      });
      hls.loadSource(playlist);
      hls.attachMedia(video);
      hls.on(Hls.Events.MANIFEST_PARSED, () => void video.play().catch(() => undefined));
      return () => hls.destroy();
    }
    video.src = playlist; // Safari: native HLS
    void video.play().catch(() => undefined);
    return () => {
      video.removeAttribute("src");
      video.load();
    };
  }, [playlist, live]);

  const realtime = session.speed >= 0.97;
  return (
    <div className="overflow-hidden rounded-xl border border-bg-3 bg-bg-2">
      <div className="relative aspect-video bg-black">
        <video ref={videoRef} muted playsInline className="h-full w-full object-contain" />
        <div className="pointer-events-none absolute left-2 top-2 flex flex-wrap gap-1.5">
          <Badge tone={session.gpu ? "gpu" : "cpu"}>
            {session.gpu ? "GPU" : "CPU"} · {session.encoder}
          </Badge>
          {session.node !== "local" && <Badge tone="node">{session.node}</Badge>}
        </div>
        {(session.status === "starting" || playerError) && (
          <div className="absolute inset-0 grid place-items-center text-sm text-text-3">
            {playerError ? `Player: ${playerError}` : "Starting…"}
          </div>
        )}
      </div>
      <div className="space-y-2 p-3">
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">
            <div className="truncate text-sm font-medium text-text-1">{session.label}</div>
            <div className="truncate text-xs text-text-3">{session.pipeline}</div>
          </div>
          <button
            type="button"
            onClick={onStop}
            disabled={stopping}
            className="shrink-0 rounded-md border border-bg-3 px-2.5 py-1 text-xs text-text-3 transition hover:border-red-800 hover:text-red-300 disabled:opacity-50"
          >
            {stopping ? "Stopping…" : "Stop"}
          </button>
        </div>
        <dl className="grid grid-cols-4 gap-2 text-center">
          <Metric label="fps" value={session.fps.toFixed(0)} />
          <Metric
            label="speed"
            value={`${session.speed.toFixed(2)}x`}
            className={realtime ? "text-emerald-400" : "text-amber-400"}
          />
          <Metric label="ffmpeg CPU" value={`${session.cpu_percent.toFixed(0)}%`} />
          <Metric label="dropped" value={String(session.dropped_frames)} />
        </dl>
        <div className="text-[11px] text-text-3">
          {session.codec.toUpperCase()} · {session.renditions.join(" / ")}
          {session.bitrate_kbps > 0 && ` · ${Math.round(session.bitrate_kbps)} kb/s`}
          {` · up ${Math.round(session.uptime_s)}s`}
        </div>
      </div>
    </div>
  );
}

function Metric({ label, value, className }: { label: string; value: string; className?: string }) {
  return (
    <div className="rounded-md bg-bg px-1 py-1.5">
      <dd className={cn("font-mono text-sm tabular-nums text-text-1", className)}>{value}</dd>
      <dt className="text-[10px] uppercase tracking-wider text-text-3">{label}</dt>
    </div>
  );
}

function Badge({ tone, children }: { tone: "gpu" | "cpu" | "node"; children: ReactNode }) {
  return (
    <span
      className={cn(
        "rounded px-1.5 py-0.5 text-[11px] font-semibold backdrop-blur",
        tone === "gpu" && "bg-[#76b900]/90 text-black",
        tone === "cpu" && "bg-sky-500/90 text-black",
        tone === "node" && "bg-black/70 text-text-1",
      )}
    >
      {children}
    </span>
  );
}
