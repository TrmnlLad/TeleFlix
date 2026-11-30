// TeleFlix's own player for streams re-encoded on the GPU (NVENC).
//
// The source is an event playlist that grows as the GPU encodes ahead of
// real time, so the seek bar shows three layers: what the GPU has encoded so
// far (seekable), what the browser has buffered, and what has played. The
// stats panel ("i") shows the encoder live: pipeline, speed vs real time,
// how far ahead of you the GPU is, and the rendition hls.js picked.

import Hls, { type Level } from "hls.js";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  ArrowsPointingInIcon,
  ArrowsPointingOutIcon,
  Cog6ToothIcon,
  InformationCircleIcon,
  PauseIcon,
  PlayIcon,
  SpeakerWaveIcon,
  SpeakerXMarkIcon,
} from "@heroicons/react/24/solid";

import { cn } from "@/lib/cn";
import type { Session } from "@/features/lab/api";

const PREFS_KEY = "teleflix-gpu-player";

interface Prefs {
  volume: number;
  muted: boolean;
  level: number; // -1 = auto
}

function readPrefs(): Prefs {
  try {
    const p = JSON.parse(localStorage.getItem(PREFS_KEY) ?? "{}") as Partial<Prefs>;
    return { volume: p.volume ?? 1, muted: p.muted ?? false, level: p.level ?? -1 };
  } catch {
    return { volume: 1, muted: false, level: -1 };
  }
}

function writePrefs(p: Prefs): void {
  try {
    localStorage.setItem(PREFS_KEY, JSON.stringify(p));
  } catch {
    /* private mode */
  }
}

export function fmtTime(s: number): string {
  if (!Number.isFinite(s) || s < 0) return "0:00";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = Math.floor(s % 60);
  return h > 0 ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}

export function GpuPlayer({
  src,
  session,
  sourceDuration,
  title,
  gpuName,
  onPosition,
}: {
  src: string;
  session: Session;
  /** Length of the original title, when known (the encoded part grows toward it). */
  sourceDuration: number | null;
  title: string;
  gpuName: string;
  /** Reports playback position, so a fallback player can resume there. */
  onPosition?: (seconds: number) => void;
}): ReactNode {
  const wrapRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  const hideTimer = useRef<number | undefined>(undefined);
  const prefsRef = useRef<Prefs>(readPrefs());
  const onPositionRef = useRef(onPosition);
  onPositionRef.current = onPosition;

  const [playing, setPlaying] = useState(false);
  const [waiting, setWaiting] = useState(true);
  const [time, setTime] = useState(0);
  const [buffered, setBuffered] = useState(0);
  const [encoded, setEncoded] = useState(0);
  const [volume, setVolume] = useState(prefsRef.current.volume);
  const [muted, setMuted] = useState(prefsRef.current.muted);
  const [levels, setLevels] = useState<Level[]>([]);
  const [level, setLevel] = useState(prefsRef.current.level);
  const [playingLevel, setPlayingLevel] = useState(-1);
  const [bandwidth, setBandwidth] = useState(0);
  const [dropped, setDropped] = useState(0);
  const [menu, setMenu] = useState(false);
  const [stats, setStats] = useState(false);
  const [chrome, setChrome] = useState(true);
  const [fullscreen, setFullscreen] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [hoverX, setHoverX] = useState<number | null>(null);

  // ── hls.js ────────────────────────────────────────────────────────────
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    video.volume = prefsRef.current.volume;
    video.muted = prefsRef.current.muted;
    if (!Hls.isSupported()) {
      video.src = src; // Safari: native HLS handles event playlists itself
      void video.play().catch(() => undefined);
      return () => {
        video.removeAttribute("src");
        video.load();
      };
    }
    const hls = new Hls({
      startPosition: 0, // an event playlist would otherwise start at its live edge
      maxBufferLength: 60,
      maxMaxBufferLength: 180,
      manifestLoadingMaxRetry: 10,
      levelLoadingMaxRetry: 10,
      fragLoadingMaxRetry: 6,
    });
    hlsRef.current = hls;
    // Retry budget for fatal errors; refilled after every good fragment, so a
    // long movie can ride out many transient hiccups.
    let recoveries = 0;
    hls.on(Hls.Events.FRAG_LOADED, () => {
      recoveries = 0;
    });
    hls.on(Hls.Events.MANIFEST_PARSED, (_e, data) => {
      setLevels(data.levels);
      if (prefsRef.current.level >= 0 && prefsRef.current.level < data.levels.length) {
        hls.currentLevel = prefsRef.current.level;
      }
      void video.play().catch(() => setPlaying(false));
    });
    hls.on(Hls.Events.LEVEL_SWITCHED, (_e, d) => setPlayingLevel(d.level));
    hls.on(Hls.Events.LEVEL_UPDATED, (_e, d) => setEncoded(d.details.totalduration));
    hls.on(Hls.Events.FRAG_LOADED, () => setBandwidth(hls.bandwidthEstimate));
    hls.on(Hls.Events.ERROR, (_e, data) => {
      if (!data.fatal) return;
      // A truncated or empty playlist read (levelParsingError) is transient
      // too: reload rather than give up.
      const transient =
        data.type === Hls.ErrorTypes.NETWORK_ERROR || data.details === Hls.ErrorDetails.LEVEL_PARSING_ERROR;
      if (recoveries < 8 && transient) {
        recoveries += 1;
        window.setTimeout(() => hls.startLoad(), 1000 * recoveries);
      } else if (recoveries < 6 && data.type === Hls.ErrorTypes.MEDIA_ERROR) {
        recoveries += 1;
        hls.recoverMediaError();
      } else {
        setError(data.details);
      }
    });
    hls.loadSource(src);
    hls.attachMedia(video);
    return () => {
      hls.destroy();
      hlsRef.current = null;
    };
  }, [src]);

  // ── video element events ──────────────────────────────────────────────
  useEffect(() => {
    const v = videoRef.current;
    if (!v) return;
    const onTime = () => {
      setTime(v.currentTime);
      onPositionRef.current?.(v.currentTime);
      const b = v.buffered;
      for (let i = 0; i < b.length; i++) {
        if (b.start(i) <= v.currentTime + 0.5 && b.end(i) >= v.currentTime) {
          setBuffered(b.end(i));
          break;
        }
      }
      const q = v.getVideoPlaybackQuality?.();
      if (q) setDropped(q.droppedVideoFrames);
      // Safari path (no hls.js): the seekable range is the encoded part.
      if (!hlsRef.current && v.seekable.length) setEncoded(v.seekable.end(v.seekable.length - 1));
    };
    const on = (ev: string, fn: () => void) => {
      v.addEventListener(ev, fn);
      return () => v.removeEventListener(ev, fn);
    };
    const offs = [
      on("timeupdate", onTime),
      on("progress", onTime),
      on("play", () => setPlaying(true)),
      on("pause", () => setPlaying(false)),
      on("waiting", () => setWaiting(true)),
      on("playing", () => setWaiting(false)),
      on("canplay", () => setWaiting(false)),
      on("volumechange", () => {
        setVolume(v.volume);
        setMuted(v.muted);
        prefsRef.current = { ...prefsRef.current, volume: v.volume, muted: v.muted };
        writePrefs(prefsRef.current);
      }),
    ];
    return () => offs.forEach((off) => off());
  }, []);

  useEffect(() => {
    const onFs = () => setFullscreen(document.fullscreenElement === wrapRef.current);
    document.addEventListener("fullscreenchange", onFs);
    return () => document.removeEventListener("fullscreenchange", onFs);
  }, []);

  // ── controls ──────────────────────────────────────────────────────────
  const encodedEnd = Math.max(encoded, session.out_time_s ?? 0);
  const total = sourceDuration && sourceDuration > encodedEnd ? sourceDuration : encodedEnd;
  const doneEncoding = session.status === "ended" && !session.error;

  const poke = useCallback(() => {
    setChrome(true);
    window.clearTimeout(hideTimer.current);
    hideTimer.current = window.setTimeout(() => {
      if (!videoRef.current?.paused) setChrome(false);
    }, 2800);
  }, []);
  useEffect(() => () => window.clearTimeout(hideTimer.current), []);

  const toggle = useCallback(() => {
    const v = videoRef.current;
    if (!v) return;
    if (v.paused) void v.play().catch(() => undefined);
    else v.pause();
    poke();
  }, [poke]);

  const seekTo = useCallback(
    (t: number) => {
      const v = videoRef.current;
      if (!v) return;
      // Only the encoded part exists yet; stay a little behind its edge.
      v.currentTime = Math.max(0, Math.min(t, Math.max(0, encodedEnd - 2)));
      poke();
    },
    [encodedEnd, poke],
  );

  const pickLevel = (i: number) => {
    const hls = hlsRef.current;
    if (hls) hls.currentLevel = i;
    setLevel(i);
    prefsRef.current = { ...prefsRef.current, level: i };
    writePrefs(prefsRef.current);
    setMenu(false);
  };

  const toggleFullscreen = () => {
    const el = wrapRef.current;
    if (!el) return;
    if (document.fullscreenElement) void document.exitFullscreen();
    else void el.requestFullscreen?.().catch(() => undefined);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      const v = videoRef.current;
      if (!v) return;
      const k = e.key.toLowerCase();
      if (k === " " || k === "k") toggle();
      else if (k === "arrowleft" || k === "j") seekTo(v.currentTime - (k === "j" ? 10 : 5));
      else if (k === "arrowright" || k === "l") seekTo(v.currentTime + (k === "l" ? 10 : 5));
      else if (k === "arrowup") v.volume = Math.min(1, v.volume + 0.1);
      else if (k === "arrowdown") v.volume = Math.max(0, v.volume - 0.1);
      else if (k === "m") v.muted = !v.muted;
      else if (k === "f") toggleFullscreen();
      else if (k === "i") setStats((s) => !s);
      else return;
      e.preventDefault();
      poke();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [toggle, seekTo, poke]);

  const pct = (t: number) => (total > 0 ? `${Math.min(100, (t / total) * 100)}%` : "0%");
  const activeLevel = level >= 0 ? level : playingLevel;
  const levelName = (i: number) => (levels[i] ? `${levels[i].height}p` : "");
  const ahead = Math.max(0, encodedEnd - time);
  const showChrome = chrome || !playing || menu;

  return (
    <div
      ref={wrapRef}
      className={cn(
        "group relative w-full select-none overflow-hidden bg-black",
        fullscreen ? "h-full" : "aspect-video rounded-lg",
        !showChrome && "cursor-none",
      )}
      onMouseMove={poke}
      onMouseLeave={() => playing && setChrome(false)}
    >
      <video
        ref={videoRef}
        playsInline
        className="h-full w-full object-contain"
        onClick={toggle}
        onDoubleClick={toggleFullscreen}
      />

      {/* GPU badge */}
      <div
        className={cn(
          "pointer-events-none absolute left-3 top-3 flex items-center gap-2 transition-opacity duration-300",
          showChrome ? "opacity-100" : "opacity-0",
        )}
      >
        <span className="rounded bg-[#76b900] px-2 py-0.5 text-[11px] font-bold tracking-wide text-black shadow">
          {gpuName} · {session.encoder.replace("h264_", "").toUpperCase()}
        </span>
        <span className="hidden truncate text-sm font-medium text-white/90 drop-shadow sm:inline">{title}</span>
      </div>

      {/* Spinner / error */}
      {(waiting || error) && (
        <div className="pointer-events-none absolute inset-0 grid place-items-center">
          {error ? (
            <div className="rounded-lg bg-black/80 px-4 py-3 text-sm text-red-300">Player error: {error}</div>
          ) : (
            <div className="h-12 w-12 animate-spin rounded-full border-4 border-white/20 border-t-[#76b900]" />
          )}
        </div>
      )}

      {/* Big play button when paused */}
      {!playing && !waiting && !error && (
        <button
          type="button"
          onClick={toggle}
          aria-label="Play"
          className="absolute left-1/2 top-1/2 grid h-20 w-20 -translate-x-1/2 -translate-y-1/2 place-items-center rounded-full bg-black/60 text-white backdrop-blur transition hover:scale-105 hover:bg-[#76b900] hover:text-black"
        >
          <PlayIcon className="ml-1 h-10 w-10" />
        </button>
      )}

      {/* Stats for nerds */}
      {stats && (
        <div className="absolute right-3 top-3 w-64 rounded-lg bg-black/80 p-3 font-mono text-[11px] leading-5 text-white/90 backdrop-blur">
          <div className="mb-1 flex justify-between font-sans text-xs font-semibold text-[#76b900]">
            <span>GPU stream</span>
            <button type="button" onClick={() => setStats(false)} className="text-white/60 hover:text-white">
              ✕
            </button>
          </div>
          <Row k="node" v={session.node === "local" ? "this server" : session.node} />
          <Row k="encoder" v={session.encoder} />
          <Row k="pipeline" v={session.pipeline} />
          <Row k="encode speed" v={doneEncoding ? "done" : `${session.speed.toFixed(1)}x real time`} />
          <Row k="encode fps" v={doneEncoding ? "-" : session.fps.toFixed(0)} />
          <Row k="GPU ahead by" v={doneEncoding ? "whole title" : fmtTime(ahead)} />
          <Row k="encoded" v={`${fmtTime(encodedEnd)}${sourceDuration ? ` / ${fmtTime(sourceDuration)}` : ""}`} />
          <Row k="rendition" v={`${levelName(playingLevel) || "-"}${level < 0 ? " (auto)" : ""}`} />
          <Row k="bitrate" v={levels[playingLevel] ? `${Math.round(levels[playingLevel].bitrate / 1000)} kb/s` : "-"} />
          <Row k="bandwidth" v={bandwidth ? `${(bandwidth / 1e6).toFixed(1)} Mb/s` : "-"} />
          <Row k="buffer" v={`${Math.max(0, buffered - time).toFixed(0)} s`} />
          <Row k="dropped frames" v={String(dropped)} />
        </div>
      )}

      {/* Bottom controls */}
      <div
        className={cn(
          "absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/90 via-black/50 to-transparent px-3 pb-2 pt-10 transition-opacity duration-300",
          showChrome ? "opacity-100" : "pointer-events-none opacity-0",
        )}
      >
        {/* Seek bar: encoded (GPU green) > buffered > played */}
        <div
          className="group/seek relative h-5 cursor-pointer"
          onMouseMove={(e) => {
            const r = e.currentTarget.getBoundingClientRect();
            setHoverX(Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)));
          }}
          onMouseLeave={() => setHoverX(null)}
          onClick={(e) => {
            const r = e.currentTarget.getBoundingClientRect();
            seekTo(((e.clientX - r.left) / r.width) * total);
          }}
        >
          <div className="absolute inset-x-0 top-1/2 h-1 -translate-y-1/2 overflow-hidden rounded-full bg-white/15 transition-all group-hover/seek:h-1.5">
            <div className="absolute inset-y-0 left-0 bg-[#76b900]/45" style={{ width: pct(encodedEnd) }} />
            <div className="absolute inset-y-0 left-0 bg-white/35" style={{ width: pct(buffered) }} />
            <div className="absolute inset-y-0 left-0 bg-accent" style={{ width: pct(time) }} />
          </div>
          <div
            className="absolute top-1/2 h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 rounded-full bg-accent opacity-0 shadow transition group-hover/seek:opacity-100"
            style={{ left: pct(time) }}
          />
          {hoverX !== null && total > 0 && (
            <div
              className="absolute -top-7 -translate-x-1/2 rounded bg-black/90 px-1.5 py-0.5 font-mono text-[11px] text-white"
              style={{ left: `${hoverX * 100}%` }}
            >
              {fmtTime(hoverX * total)}
              {hoverX * total > encodedEnd && <span className="text-[#76b900]"> · encoding</span>}
            </div>
          )}
        </div>

        <div className="mt-1 flex items-center gap-1 text-white sm:gap-2">
          <IconBtn label={playing ? "Pause" : "Play"} onClick={toggle}>
            {playing ? <PauseIcon className="h-6 w-6" /> : <PlayIcon className="h-6 w-6" />}
          </IconBtn>
          <IconBtn label="Back 10 seconds" onClick={() => seekTo(time - 10)}>
            <span className="text-xs font-bold">-10</span>
          </IconBtn>
          <IconBtn label="Forward 10 seconds" onClick={() => seekTo(time + 10)}>
            <span className="text-xs font-bold">+10</span>
          </IconBtn>
          <div className="group/vol flex items-center">
            <IconBtn
              label={muted ? "Unmute" : "Mute"}
              onClick={() => {
                const v = videoRef.current;
                if (v) v.muted = !v.muted;
              }}
            >
              {muted || volume === 0 ? <SpeakerXMarkIcon className="h-5 w-5" /> : <SpeakerWaveIcon className="h-5 w-5" />}
            </IconBtn>
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={muted ? 0 : volume}
              aria-label="Volume"
              onChange={(e) => {
                const v = videoRef.current;
                if (!v) return;
                v.volume = Number(e.target.value);
                v.muted = v.volume === 0;
              }}
              className="hidden w-0 accent-[#76b900] transition-all group-hover/vol:w-20 sm:block"
            />
          </div>
          <div className="ml-1 font-mono text-xs tabular-nums text-white/85">
            {fmtTime(time)} <span className="text-white/45">/ {fmtTime(total)}</span>
          </div>
          {!doneEncoding && sourceDuration ? (
            <div className="ml-2 hidden items-center gap-1.5 text-[11px] text-[#9be000] md:flex">
              <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-[#76b900]" />
              encoding {session.speed.toFixed(1)}x · {Math.min(100, Math.round((encodedEnd / sourceDuration) * 100))}%
            </div>
          ) : null}

          <div className="ml-auto flex items-center gap-1">
            <IconBtn label="Stats" onClick={() => setStats((s) => !s)} active={stats}>
              <InformationCircleIcon className="h-5 w-5" />
            </IconBtn>
            <div className="relative">
              <IconBtn label="Quality" onClick={() => setMenu((m) => !m)} active={menu}>
                <Cog6ToothIcon className="h-5 w-5" />
                {activeLevel >= 0 && (
                  <span className="absolute -right-0.5 -top-0.5 rounded bg-[#76b900] px-0.5 text-[8px] font-bold leading-3 text-black">
                    {levels[activeLevel]?.height >= 1080 ? "HD" : levelName(activeLevel).replace("p", "")}
                  </span>
                )}
              </IconBtn>
              {menu && (
                <div className="absolute bottom-10 right-0 w-44 overflow-hidden rounded-lg bg-black/90 py-1 text-sm backdrop-blur">
                  <div className="px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-white/50">Quality</div>
                  <MenuItem on={level === -1} onClick={() => pickLevel(-1)}>
                    Auto{level === -1 && playingLevel >= 0 ? ` (${levelName(playingLevel)})` : ""}
                  </MenuItem>
                  {levels
                    .map((l, i) => ({ l, i }))
                    .sort((a, b) => b.l.height - a.l.height)
                    .map(({ l, i }) => (
                      <MenuItem key={i} on={level === i} onClick={() => pickLevel(i)}>
                        {l.height}p <span className="text-white/45">· {Math.round(l.bitrate / 1000)} kb/s</span>
                      </MenuItem>
                    ))}
                </div>
              )}
            </div>
            <IconBtn label={fullscreen ? "Exit full screen" : "Full screen"} onClick={toggleFullscreen}>
              {fullscreen ? <ArrowsPointingInIcon className="h-5 w-5" /> : <ArrowsPointingOutIcon className="h-5 w-5" />}
            </IconBtn>
          </div>
        </div>
      </div>
    </div>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex justify-between gap-3">
      <span className="text-white/50">{k}</span>
      <span className="truncate text-right">{v}</span>
    </div>
  );
}

function IconBtn({
  label,
  onClick,
  children,
  active,
}: {
  label: string;
  onClick: () => void;
  children: ReactNode;
  active?: boolean;
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      className={cn(
        "relative grid h-9 min-w-9 place-items-center rounded-md px-1 transition hover:bg-white/15 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#76b900]",
        active && "bg-white/15",
      )}
    >
      {children}
    </button>
  );
}

function MenuItem({ on, onClick, children }: { on: boolean; onClick: () => void; children: ReactNode }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn("flex w-full items-center gap-2 px-3 py-1.5 text-left hover:bg-white/10", on && "text-[#9be000]")}
    >
      <span className="w-3">{on ? "✓" : ""}</span>
      {children}
    </button>
  );
}
