import { useEffect, useMemo, useRef, useState } from "react";
import Hls, { type Level } from "hls.js";
import {
  ArrowPathIcon,
  Cog6ToothIcon,
  ExclamationTriangleIcon,
  ServerIcon,
} from "@heroicons/react/24/outline";

const STORAGE_KEY = "teleflix-player-prefs";

interface PlayerPrefs {
  preferredHeight?: number; // -1 = auto
  volume?: number;
  muted?: boolean;
}

export interface ServerOption {
  name: string;
  label?: string;
  audio?: string;
  is_default?: boolean;
  is_4k?: boolean;
  m3u8_url?: string;
}

interface Props {
  m3u8Url: string;
  title: string;
  posterUrl?: string;
  onRefreshSource?: () => void;
  isRefreshing?: boolean;
  // Server provider picker
  servers?: ServerOption[];
  selectedServer?: string;
  onServerChange?: (serverName: string) => void;
  /** Start here (seconds), e.g. when taking over from the GPU player. */
  startAt?: number;
}

type Status = "loading" | "ready" | "error";

export function HlsPlayer({
  m3u8Url,
  title,
  posterUrl,
  onRefreshSource,
  isRefreshing = false,
  servers,
  selectedServer,
  onServerChange,
  startAt,
}: Props) {
  const videoRef = useRef<HTMLVideoElement>(null);
  const hlsRef = useRef<Hls | null>(null);
  const [status, setStatus] = useState<Status>("loading");
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [levels, setLevels] = useState<Level[]>([]);
  const [currentLevel, setCurrentLevel] = useState<number>(-1); // -1 = auto
  const [showSettings, setShowSettings] = useState(false);
  const [showServers, setShowServers] = useState(false);

  const prefs = useMemo<PlayerPrefs>(() => readPrefs(), []);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;

    setStatus("loading");
    setErrorMessage(null);
    setLevels([]);
    setCurrentLevel(prefs.preferredHeight ?? -1);

    if (prefs.volume != null) video.volume = prefs.volume;
    if (prefs.muted != null) video.muted = prefs.muted;

    if (Hls.isSupported()) {
      const hls = new Hls({
        startPosition: startAt && startAt > 0 ? startAt : -1,
        // VOD-tuned config. Earlier iteration used larger buffers
        // (60s/600s/100MB) — those were too aggressive on
        // memory-constrained surfaces (Pi 4 WebView, older phones)
        // and caused the WebView's renderer to be evicted by Android
        // when a sibling Activity opened. These numbers are still
        // smoother than hls.js defaults (30s/8s) but well within a
        // healthy memory budget on every target device.
        enableWorker: true,
        lowLatencyMode: false,
        // Forward buffer: 30s steady-state, up to 5min if bandwidth
        // allows. Default is 30s/600s; the maxMaxBufferLength bump
        // keeps long-watch sessions on fast networks from oscillating
        // between fill/drain.
        maxBufferLength: 30,
        maxMaxBufferLength: 300,
        // Memory cap. 60MB at 5Mbps fills ~95s; at 10Mbps fills ~48s.
        // Avoids the 100MB+ pressure that was triggering Android
        // lowmemory eviction in the previous iteration.
        maxBufferSize: 60 * 1000 * 1000,
        // Short back-buffer for scrubs without re-fetching.
        backBufferLength: 30,
        // Per-fragment timeout. Default 20s is tight when the VidFast
        // referer-proxied path adds an extra hop; 30s gives the proxy
        // chain headroom before declaring a fragment dead.
        fragLoadingTimeOut: 30_000,
        manifestLoadingTimeOut: 15_000,
        // ABR tuning — slightly conservative on the slow EWMA so a
        // brief throughput drop doesn't immediately step down quality.
        abrEwmaFastVoD: 3.0,
        abrEwmaSlowVoD: 9.0,
        // Skip levels the player size can't actually render — saves
        // bandwidth + decode CPU on phones rendering at 720p max.
        capLevelToPlayerSize: true,
      });
      hls.loadSource(m3u8Url);
      hls.attachMedia(video);
      hlsRef.current = hls;

      hls.on(Hls.Events.MANIFEST_PARSED, (_e, data) => {
        setLevels(data.levels);
        setStatus("ready");
        // Apply preferred height if it matches an available level.
        if (prefs.preferredHeight && prefs.preferredHeight !== -1) {
          const idx = data.levels.findIndex((l) => l.height === prefs.preferredHeight);
          if (idx !== -1) {
            hls.currentLevel = idx;
            setCurrentLevel(idx);
          }
        }
      });

      hls.on(Hls.Events.LEVEL_SWITCHED, (_e, data) => {
        setCurrentLevel(data.level);
      });

      hls.on(Hls.Events.ERROR, (_e, data) => {
        if (!data.fatal) return;
        switch (data.type) {
          case Hls.ErrorTypes.NETWORK_ERROR:
            // Try recovering once before declaring failure.
            try {
              hls.startLoad();
              return;
            } catch {
              // fallthrough
            }
            break;
          case Hls.ErrorTypes.MEDIA_ERROR:
            try {
              hls.recoverMediaError();
              return;
            } catch {
              // fallthrough
            }
            break;
        }
        setStatus("error");
        setErrorMessage(`${data.type}: ${data.details}`);
      });

      return () => {
        hls.destroy();
        hlsRef.current = null;
      };
    }

    // Last-resort: native HLS (Safari pre-iOS-17.1). Will fail on this source's
    // disguised segments, but better than nothing.
    if (video.canPlayType("application/vnd.apple.mpegurl")) {
      video.src = m3u8Url;
      const onReady = () => setStatus("ready");
      const onError = () => {
        setStatus("error");
        setErrorMessage(
          "Native HLS playback failed. Update iOS or use a browser with hls.js support."
        );
      };
      video.addEventListener("loadedmetadata", onReady);
      video.addEventListener("error", onError);
      return () => {
        video.removeEventListener("loadedmetadata", onReady);
        video.removeEventListener("error", onError);
      };
    }

    setStatus("error");
    setErrorMessage("This browser doesn't support HLS playback.");
  }, [m3u8Url, prefs.preferredHeight, prefs.volume, prefs.muted]);

  const persistVolume = () => {
    const v = videoRef.current;
    if (!v) return;
    writePrefs({ ...readPrefs(), volume: v.volume, muted: v.muted });
  };

  const switchLevel = (idx: number, height: number | null) => {
    const hls = hlsRef.current;
    if (!hls) return;
    hls.currentLevel = idx;
    setCurrentLevel(idx);
    setShowSettings(false);
    writePrefs({ ...readPrefs(), preferredHeight: height ?? -1 });
  };

  const dedupedLevels = useMemo(() => {
    // hls.js sometimes reports duplicate heights — collapse to one entry per height.
    const seen = new Set<number>();
    return levels
      .map((l, i) => ({ ...l, _index: i }))
      .filter((l) => {
        if (seen.has(l.height)) return false;
        seen.add(l.height);
        return true;
      })
      .sort((a, b) => b.height - a.height);
  }, [levels]);

  const currentHeight =
    currentLevel === -1
      ? null
      : levels[currentLevel]?.height ?? null;

  return (
    <div className="relative w-full overflow-hidden bg-black" style={{ aspectRatio: "16 / 9" }}>
      {posterUrl && status !== "ready" && (
        <img
          src={posterUrl}
          alt=""
          className="absolute inset-0 h-full w-full object-cover opacity-50"
        />
      )}

      <video
        ref={videoRef}
        title={title}
        controls
        autoPlay
        playsInline
        onVolumeChange={persistVolume}
        className="absolute inset-0 h-full w-full"
      />

      {/* Top-right control cluster */}
      <div className="pointer-events-none absolute right-3 top-3 z-30 flex items-center gap-2">
        {/* Server provider picker */}
        {servers && servers.length > 1 && onServerChange && (
          <div className="pointer-events-auto relative">
            <button
              onClick={() => {
                setShowServers((s) => !s);
                setShowSettings(false);
              }}
              title="Switch source server"
              className="inline-flex items-center gap-1.5 rounded-md border border-white/20 bg-black/50 px-2.5 py-1.5 text-xs font-medium text-white shadow backdrop-blur transition hover:bg-black/70"
            >
              <ServerIcon className="h-3.5 w-3.5" />
              {(() => {
                const active = servers?.find((s) => s.name === selectedServer);
                return active?.label ?? selectedServer ?? "Server";
              })()}
            </button>
            {showServers && (
              <div className="absolute right-0 mt-2 max-h-80 min-w-[180px] overflow-y-auto rounded-md border border-white/15 bg-gray-900/95 text-sm shadow-lg backdrop-blur">
                <div className="px-3 py-1.5 text-[10px] uppercase tracking-wider text-gray-500">
                  Server
                </div>
                {servers.map((srv) => {
                  const active = srv.name === selectedServer;
                  return (
                    <button
                      key={srv.name}
                      onClick={() => {
                        if (!active) onServerChange(srv.name);
                        setShowServers(false);
                      }}
                      className={`flex w-full items-center justify-between gap-3 px-3 py-2 text-left transition hover:bg-white/10 ${active ? "text-indigo-300" : "text-gray-200"}`}
                    >
                      <span className="flex flex-col">
                        <span className="flex items-center gap-1.5">
                          {srv.label ?? srv.name}
                          {srv.is_4k && (
                            <span className="rounded bg-amber-500/20 px-1 text-[9px] font-bold uppercase text-amber-300">
                              4K
                            </span>
                          )}
                          {srv.is_default && !active && (
                            <span className="text-[9px] uppercase tracking-wider text-gray-500">
                              default
                            </span>
                          )}
                        </span>
                        <span className="text-[10px] text-gray-500">
                          {srv.label && srv.label !== srv.name ? srv.name : srv.audio}
                        </span>
                      </span>
                      {active && <span className="text-xs">●</span>}
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        )}

        {/* Quality picker (HLS variants) */}
        {dedupedLevels.length > 0 && (
          <div className="pointer-events-auto relative">
            <button
              onClick={() => setShowSettings((s) => !s)}
              title="Quality"
              className="inline-flex items-center gap-1.5 rounded-md border border-white/20 bg-black/50 px-2.5 py-1.5 text-xs font-medium text-white shadow backdrop-blur transition hover:bg-black/70"
            >
              <Cog6ToothIcon className="h-3.5 w-3.5" />
              {currentHeight ? `${currentHeight}p` : "Auto"}
            </button>
            {showSettings && (
              <div className="absolute right-0 mt-2 min-w-[140px] overflow-hidden rounded-md border border-white/15 bg-gray-900/95 text-sm shadow-lg backdrop-blur">
                <div className="px-3 py-1.5 text-[10px] uppercase tracking-wider text-gray-500">
                  Quality
                </div>
                <button
                  onClick={() => switchLevel(-1, null)}
                  className={`flex w-full items-center justify-between px-3 py-1.5 text-left transition hover:bg-white/10 ${currentLevel === -1 ? "text-indigo-300" : "text-gray-200"}`}
                >
                  <span>Auto</span>
                  {currentLevel === -1 && <span className="text-xs">●</span>}
                </button>
                {dedupedLevels.map((l) => (
                  <button
                    key={l._index}
                    onClick={() => switchLevel(l._index, l.height)}
                    className={`flex w-full items-center justify-between px-3 py-1.5 text-left transition hover:bg-white/10 ${currentLevel === l._index ? "text-indigo-300" : "text-gray-200"}`}
                  >
                    <span>{l.height}p</span>
                    {currentLevel === l._index && <span className="text-xs">●</span>}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {onRefreshSource && (
          <button
            onClick={onRefreshSource}
            disabled={isRefreshing}
            title="Re-extract stream (use if playback breaks or token expired)"
            className="pointer-events-auto inline-flex items-center gap-1.5 rounded-md border border-white/20 bg-black/50 px-2.5 py-1.5 text-xs font-medium text-white shadow backdrop-blur transition hover:bg-black/70 disabled:opacity-50"
          >
            <ArrowPathIcon
              className={isRefreshing ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"}
            />
            {isRefreshing ? "Refreshing" : "Refresh"}
          </button>
        )}
      </div>

      {status === "loading" && (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-black/40 text-sm text-gray-200">
          Loading stream…
        </div>
      )}

      {status === "error" && (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-black/90 p-6 text-center">
          <ExclamationTriangleIcon className="h-10 w-10 text-amber-400" />
          <div className="text-base font-semibold text-gray-100">Playback failed</div>
          {errorMessage && (
            <div className="max-w-md text-xs text-gray-500">{errorMessage}</div>
          )}
          {onRefreshSource && (
            <button
              onClick={onRefreshSource}
              disabled={isRefreshing}
              className="mt-2 inline-flex items-center gap-1.5 rounded-md bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
            >
              <ArrowPathIcon
                className={isRefreshing ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"}
              />
              {isRefreshing ? "Refreshing…" : "Re-extract source"}
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function readPrefs(): PlayerPrefs {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function writePrefs(prefs: PlayerPrefs): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    // noop — incognito etc.
  }
}
