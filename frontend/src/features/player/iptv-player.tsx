// IPTV player — dispatches on platform.
//
//   Browser (pnpm dev / desktop): hls.js engine + custom D-pad-friendly
//   controls. WebView's native HTML5 video controls aren't keyboard-
//   accessible (D-pad scrubs the timeline rather than moving focus between
//   sub-buttons), so we hide them and render real focusable <button>s.
//
//   Native (Capacitor APK on Android): hands the m3u8 URL to a custom
//   Kotlin Capacitor plugin (IptvPlayerPlugin / IptvPlayerActivity) that
//   plays via ExoPlayer in a fullscreen Activity over the WebView. Real
//   hardware decode via Android MediaCodec — fixes Pi 4 buffer issues.
//
// MANDATORY UNMOUNT CLEANUP CONTRACT (both paths must satisfy):
//   call POST /iptv/stream/release/{session_id} within ~1s of the user
//   leaving a channel. Browser uses navigator.sendBeacon. Native uses
//   the plugin's "release" event (fired from Activity.onDestroy) plus
//   a redundant fetch keepalive on React unmount. Without this contract,
//   channel-switching gives 5-min IPTV_SLOT_BUSY errors until the idle
//   reaper sweeps.

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import Hls from "hls.js";
import {
  ArrowsPointingInIcon,
  ArrowsPointingOutIcon,
  PauseIcon,
  PlayIcon,
  SpeakerWaveIcon,
  SpeakerXMarkIcon,
} from "@heroicons/react/24/solid";

import { apiUrl } from "@/lib/api-base";
import { cn } from "@/lib/cn";
import { isNative } from "@/lib/native";
import { apiFetch } from "@/lib/api-fetch";
import { detectEngine } from "@/lib/stream-type";
import {
  onNativeError,
  onNativeRelease,
  startNativeIptv,
  stopNativeIptv,
} from "@/plugins/iptv-native";

interface IptvPlayerProps {
  src: string;
  sessionId?: string | null;
  posterUrl?: string;
  title?: string;
  onFatalError?: (kind: "manifest" | "media" | "network") => void;
  /** Native-only: the native player Activity dismissed itself (back, error,
   * or external broadcast). Caller (LivePage) should `navigate('/live')` so
   * React Router unmounts the page and the cleanup chain finishes cleanly. */
  onNativeExit?: () => void;
}

// Phase 3: token-expiry recovery. Xtream-style providers sign their CDN URL
// with a timestamp+hash that is valid for ~1 hour. After that the CDN starts
// rejecting segment fetches (typically 403/410/458) — the symptom is "channel
// played fine for an hour then died." `/iptv/stream/refresh/{session_id}`
// re-mints the upstream token without dropping the slot, so the player can
// resume in place.
//
// Returns a tagged result so callers can decide whether to retry the player
// vs. propagate up to LivePage's acquire.refetch() (which preempts the slot
// and starts a fresh session).
type RefreshResult = "ok" | "needs_reacquire" | "upstream_busy" | "error";

async function refreshIptvSession(sessionId: string): Promise<RefreshResult> {
  if (!sessionId) return "error";
  try {
    const r = await apiFetch(apiUrl(`/iptv/stream/refresh/${sessionId}`), {
      method: "POST",
    });
    if (r.ok) return "ok";
    if (r.status === 410) return "needs_reacquire";
    if (r.status === 409) return "upstream_busy";
    return "error";
  } catch {
    return "error";
  }
}

// Refresh budget: 3 attempts in a 60s rolling window. Keeps a thrashing
// upstream from looping us into a hot reload death-spiral; once exhausted,
// we propagate the fatal error so LivePage can re-acquire (or surface the
// SlotBusyBanner if the upstream is genuinely held elsewhere).
const REFRESH_WINDOW_MS = 60_000;
const REFRESH_BUDGET = 3;

function makeRefreshGate(): {
  shouldAttempt: () => boolean;
  reset: () => void;
} {
  const attempts: number[] = [];
  return {
    shouldAttempt() {
      const now = Date.now();
      while (attempts.length && now - attempts[0] > REFRESH_WINDOW_MS) {
        attempts.shift();
      }
      if (attempts.length >= REFRESH_BUDGET) return false;
      attempts.push(now);
      return true;
    },
    reset() {
      attempts.length = 0;
    },
  };
}

export function IptvPlayer(props: IptvPlayerProps): ReactNode {
  // The dispatch lives at the top so the rest of the file can be read as two
  // independent components. Native side has zero dependence on hls.js / DOM
  // <video>; browser side has zero dependence on the Capacitor plugin.
  if (isNative()) return <NativeIptvPlayer {...props} />;
  return <BrowserIptvPlayer {...props} />;
}

function BrowserIptvPlayer({
  src,
  sessionId,
  posterUrl,
  title,
  onFatalError,
}: IptvPlayerProps): ReactNode {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const hlsRef = useRef<Hls | null>(null);
  const refreshGateRef = useRef(makeRefreshGate());
  const [error, setError] = useState<string | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);

  useEffect(() => {
    // Standard Fullscreen API (desktop + Android Chrome + iPad Safari ≥16).
    const onChange = () => {
      const doc = document as Document & {
        webkitFullscreenElement?: Element | null;
      };
      setIsFullscreen(
        doc.fullscreenElement !== null && doc.fullscreenElement !== undefined
          ? true
          : doc.webkitFullscreenElement != null,
      );
    };
    document.addEventListener("fullscreenchange", onChange);
    document.addEventListener("webkitfullscreenchange", onChange);

    // iPhone Safari path: webkit-prefixed events fire on the <video>
    // element itself when the iOS-native fullscreen player opens/closes.
    // Without these listeners, isFullscreen state stays out of sync and
    // the fullscreen icon doesn't toggle to "exit fullscreen" mid-play.
    const v = videoRef.current as
      | (HTMLVideoElement & {
          webkitDisplayingFullscreen?: boolean;
        })
      | null;
    const onIosBegin = () => setIsFullscreen(true);
    const onIosEnd = () => setIsFullscreen(false);
    if (v) {
      v.addEventListener("webkitbeginfullscreen", onIosBegin);
      v.addEventListener("webkitendfullscreen", onIosEnd);
    }

    return () => {
      document.removeEventListener("fullscreenchange", onChange);
      document.removeEventListener("webkitfullscreenchange", onChange);
      if (v) {
        v.removeEventListener("webkitbeginfullscreen", onIosBegin);
        v.removeEventListener("webkitendfullscreen", onIosEnd);
      }
    };
  }, []);

  const toggleFullscreen = useCallback(() => {
    const container = containerRef.current;
    const video = videoRef.current as
      | (HTMLVideoElement & {
          webkitEnterFullscreen?: () => void;
          webkitExitFullscreen?: () => void;
          webkitDisplayingFullscreen?: boolean;
          webkitRequestFullscreen?: () => Promise<void>;
        })
      | null;

    // iPhone Safari path. iOS does NOT support requestFullscreen on
    // arbitrary container elements — only on <video> via the webkit-
    // prefixed API. Detect by feature-checking webkitEnterFullscreen.
    // The result is iOS's native fullscreen video player, which is
    // what users expect when they tap the fullscreen icon on iPhone.
    if (video && typeof video.webkitEnterFullscreen === "function") {
      if (video.webkitDisplayingFullscreen) {
        video.webkitExitFullscreen?.();
      } else {
        video.webkitEnterFullscreen();
      }
      return;
    }

    // Standard path (desktop + Android Chrome + Capacitor APK WebView
    // when Chromium ≥71). Fullscreen the container so our custom
    // controls stay rendered on top of the video.
    const doc = document as Document & {
      webkitFullscreenElement?: Element | null;
      webkitExitFullscreen?: () => Promise<void>;
    };
    const fsElement = doc.fullscreenElement ?? doc.webkitFullscreenElement;
    if (fsElement) {
      const exitPromise = document.exitFullscreen?.() ?? doc.webkitExitFullscreen?.();
      if (exitPromise && typeof exitPromise.catch === "function") {
        void exitPromise.catch(() => undefined);
      }
      return;
    }
    if (container) {
      const containerWithWebkit = container as HTMLDivElement & {
        webkitRequestFullscreen?: () => Promise<void>;
      };
      const req = container.requestFullscreen?.() ?? containerWithWebkit.webkitRequestFullscreen?.();
      if (req && typeof req.catch === "function") {
        void req.catch(() => {
          // Final fallback: try the <video> element directly. Some
          // older WebKit-derived browsers only allow video fullscreen.
          void video?.requestFullscreen?.().catch(() => undefined);
          void video?.webkitRequestFullscreen?.().catch(() => undefined);
        });
      }
    }
  }, []);

  // Engine attach.
  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    setError(null);
    const engine = detectEngine(src);

    if (engine === "native") {
      video.src = src;
      const onErr = () => onFatalError?.("media");
      video.addEventListener("error", onErr);
      return () => video.removeEventListener("error", onErr);
    }

    if (engine === "unplayable") {
      setError("This file format isn't playable in browser (MKV).");
      onFatalError?.("media");
      return;
    }

    if (engine === "mpegts") {
      setError("Raw TS playback ships in v2 (mpegts.js).");
      onFatalError?.("media");
      return;
    }

    if (Hls.isSupported()) {
      const hls = new Hls({
        // Live IPTV tuning. backBufferLength explicit so memory doesn't grow
        // unbounded over long sessions (default is Infinity — known footgun;
        // see brainstorm_ft.md §4.1).
        //
        // Bigplans4-era bump: maxBufferLength 30→60 and maxMaxBufferLength
        // 60→120 to absorb upstream jitter when two TVs concurrently fetch
        // segments through the same Pi proxy. backBufferLength stays at 30
        // (memory cap; live IPTV doesn't seek backwards in practice).
        // liveMaxLatencyDuration also widens 12→20 so a transient stall
        // doesn't immediately trigger the "fall behind live" ABR drop.
        backBufferLength: 30,
        maxBufferLength: 60,
        maxMaxBufferLength: 120,
        maxBufferSize: 120 * 1000 * 1000,
        liveSyncDuration: 6,
        liveMaxLatencyDuration: 20,
        capLevelToPlayerSize: true,
        // enableWorker moves segment loading + parsing onto a Web Worker,
        // freeing the main thread. Critical when 2 browser tabs (or the
        // WebView + a background tab) compete for CPU; without it,
        // re-renders and React work can stall the segment loader.
        enableWorker: true,
        // abrEwmaFastLive default is 3 anyway — make it explicit so future
        // changes don't drift it. Faster ABR adjustment on live than VOD.
        abrEwmaFastLive: 3.0,
        abrEwmaSlowLive: 9.0,
        // fragLoadingTimeOut default 20s is sometimes too tight when the
        // proxy + upstream chain hiccups. Bump to 30s so a slow segment
        // fetch retries instead of triggering a fatal NETWORK_ERROR.
        fragLoadingTimeOut: 30000,
        manifestLoadingTimeOut: 15000,
      });
      hls.loadSource(src);
      hls.attachMedia(video);
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return;
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
          // Most fatal NETWORK_ERRORs at this point are upstream signed-token
          // expiry surfacing as 410 from the segment proxy. Try to refresh the
          // upstream token in place before giving up to LivePage's reacquire.
          if (sessionId && refreshGateRef.current.shouldAttempt()) {
            void (async () => {
              const result = await refreshIptvSession(sessionId);
              if (result === "ok") {
                hlsRef.current?.startLoad();
                return;
              }
              // Refresh said the session is gone, or we hit a snag — fall back
              // to the upstream-level reacquire path. `upstream_busy` lets
              // LivePage render the SlotBusyBanner cleanly via the m3u8 fetch.
              onFatalError?.("network");
            })();
            return;
          }
          onFatalError?.("network");
        } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
          onFatalError?.("media");
        } else {
          onFatalError?.("manifest");
        }
      });
      hlsRef.current = hls;
      return () => {
        hls.destroy();
        hlsRef.current = null;
        refreshGateRef.current.reset();
      };
    }

    video.src = src;
  }, [src, onFatalError]);

  // MANDATORY: release the IPTV slot when this <video> stops being watched.
  //
  // The naive version of this hook (release on React unmount only) misses
  // the case that bit us most: iPhone Safari standalone-PWA backgrounding.
  // iOS suspends the WebView when the user goes home, locks the screen, or
  // switches apps — but it does NOT unmount React. The `useEffect` cleanup
  // never runs, so the backend keeps the slot allocated under the iPhone's
  // session-id. Other devices on the same Xtream account (Android TV APK,
  // a second tab, a friend's TV) then hit IPTV_SLOT_BUSY for up to 5 min
  // until the backend's idle reaper sweeps. We've seen this cause "live
  // tv works on phone but breaks on the Pi" symptoms in the wild.
  //
  // Fix: listen for pagehide + visibilitychange:hidden in addition to the
  // unmount path. pagehide is iOS's reliable "page is going away" signal
  // (replaces the unreliable beforeunload). visibilitychange:hidden fires
  // earlier — on backgrounding — and we debounce it 5s so a brief
  // notification check doesn't tear the session down. The `released` flag
  // makes every release path idempotent so a sequence like
  //   visibilitychange → pagehide → unmount
  // results in exactly one beacon, not three.
  //
  // sendBeacon doesn't support custom headers (browser limitation), so the
  // X-Teleflix-Profile header is omitted; release is keyed by session_id
  // so the audit-log profile field is the only thing affected. The
  // keepalive fetch fallback supports headers and gets the real profile.
  useEffect(() => {
    if (!sessionId) return;
    let released = false;
    let pendingHidden: ReturnType<typeof setTimeout> | null = null;

    const release = () => {
      if (released) return;
      released = true;
      if (pendingHidden) {
        clearTimeout(pendingHidden);
        pendingHidden = null;
      }
      const url = apiUrl(`/iptv/stream/release/${sessionId}`);
      try {
        if (typeof navigator !== "undefined" && navigator.sendBeacon) {
          navigator.sendBeacon(url);
          return;
        }
      } catch {
        /* fall through */
      }
      try {
        void apiFetch(url, { method: "POST", keepalive: true });
      } catch {
        /* best-effort */
      }
    };

    const onVisibilityChange = () => {
      if (released) return;
      if (document.visibilityState === "hidden") {
        // 5s grace covers brief notification glances; pagehide below is
        // the no-grace fallback for hard-exit cases iOS doesn't fire
        // visibilitychange for first.
        pendingHidden ??= setTimeout(release, 5_000);
      } else if (pendingHidden) {
        clearTimeout(pendingHidden);
        pendingHidden = null;
      }
    };

    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pagehide", release);

    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("pagehide", release);
      if (pendingHidden) clearTimeout(pendingHidden);
      release();
    };
  }, [sessionId]);

  return (
    <div
      ref={containerRef}
      className={cn(
        "group/player relative w-full overflow-hidden bg-black",
        isFullscreen ? "rounded-none" : "rounded-lg",
      )}
      style={isFullscreen ? undefined : { aspectRatio: "16 / 9" }}
    >
      <video
        ref={videoRef}
        title={title}
        autoPlay
        playsInline
        poster={posterUrl}
        // No `controls` — they don't navigate via D-pad on Android TV.
        // We render our own focusable buttons instead (see PlayerControls).
        className="absolute inset-0 h-full w-full object-contain"
      />
      <PlayerControls
        videoRef={videoRef}
        title={title}
        isFullscreen={isFullscreen}
        onToggleFullscreen={toggleFullscreen}
      />
      {error && (
        <div className="absolute inset-x-0 top-0 bg-black/80 px-4 py-2 text-sm text-amber-200">
          {error}
        </div>
      )}
    </div>
  );
}

interface PlayerControlsProps {
  videoRef: RefObject<HTMLVideoElement | null>;
  title?: string;
  isFullscreen: boolean;
  onToggleFullscreen: () => void;
}

function PlayerControls({
  videoRef,
  title,
  isFullscreen,
  onToggleFullscreen,
}: PlayerControlsProps): ReactNode {
  const [isPlaying, setIsPlaying] = useState(true);
  const [isMuted, setIsMuted] = useState(false);

  // Sync UI state with the underlying <video>. Listening to play/pause/
  // volumechange covers every code path that can change state — programmatic
  // calls AND user interaction with hls.js / native APIs.
  useEffect(() => {
    const v = videoRef.current;
    if (!v) return;
    const sync = () => {
      setIsPlaying(!v.paused);
      setIsMuted(v.muted);
    };
    sync();
    v.addEventListener("play", sync);
    v.addEventListener("pause", sync);
    v.addEventListener("volumechange", sync);
    return () => {
      v.removeEventListener("play", sync);
      v.removeEventListener("pause", sync);
      v.removeEventListener("volumechange", sync);
    };
  }, [videoRef]);

  const togglePlay = useCallback(() => {
    const v = videoRef.current;
    if (!v) return;
    if (v.paused) void v.play().catch(() => undefined);
    else v.pause();
  }, [videoRef]);

  const toggleMute = useCallback(() => {
    const v = videoRef.current;
    if (!v) return;
    v.muted = !v.muted;
  }, [videoRef]);

  return (
    <div
      className={cn(
        "absolute inset-x-0 bottom-0 z-10 flex items-center gap-2",
        "bg-gradient-to-t from-black/90 via-black/60 to-transparent",
        "px-3 pb-3 pt-12 sm:px-4",
      )}
    >
      <ControlButton
        onClick={togglePlay}
        ariaLabel={isPlaying ? "Pause" : "Play"}
      >
        {isPlaying ? (
          <PauseIcon className="h-5 w-5" aria-hidden />
        ) : (
          <PlayIcon className="h-5 w-5" aria-hidden />
        )}
      </ControlButton>
      <ControlButton
        onClick={toggleMute}
        ariaLabel={isMuted ? "Unmute" : "Mute"}
      >
        {isMuted ? (
          <SpeakerXMarkIcon className="h-5 w-5" aria-hidden />
        ) : (
          <SpeakerWaveIcon className="h-5 w-5" aria-hidden />
        )}
      </ControlButton>
      {title && (
        <div className="ml-1 min-w-0 flex-1 truncate text-xs font-medium text-white drop-shadow sm:ml-2 sm:text-sm">
          {title}
        </div>
      )}
      {!title && <div className="flex-1" />}
      <ControlButton
        onClick={onToggleFullscreen}
        ariaLabel={isFullscreen ? "Exit fullscreen" : "Enter fullscreen"}
      >
        {isFullscreen ? (
          <ArrowsPointingInIcon className="h-5 w-5" aria-hidden />
        ) : (
          <ArrowsPointingOutIcon className="h-5 w-5" aria-hidden />
        )}
      </ControlButton>
    </div>
  );
}

function ControlButton({
  onClick,
  ariaLabel,
  children,
}: {
  onClick: () => void;
  ariaLabel: string;
  children: ReactNode;
}): ReactNode {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={ariaLabel}
      title={ariaLabel}
      // Bigger hit-target than browser native (10ft UI). 44px meets the
      // iOS HIG touch-target floor; on desktop the visible area stays
      // visually compact via padding around the icon. focus-visible
      // ring comes from the global *:focus-visible rule in index.css.
      className={cn(
        "inline-flex h-11 w-11 shrink-0 items-center justify-center rounded-full",
        "bg-white/0 text-white transition",
        "hover:bg-white/15 focus-visible:bg-white/20",
      )}
    >
      {children}
    </button>
  );
}

// ---------------------------------------------------------------------------
// Native path (Capacitor APK only).
// ---------------------------------------------------------------------------

function NativeIptvPlayer({
  src,
  sessionId,
  title,
  onFatalError,
  onNativeExit,
}: IptvPlayerProps): ReactNode {
  // Persist the refresh budget across effect re-runs. If kept inside
  // useEffect, an unrelated dep ref change (e.g. a new useCallback identity
  // for onFatalError when LivePage's `acquire` query state shifts) would
  // re-create the gate and silently reset the 3-attempts-in-60s cap.
  const refreshGateRef = useRef(makeRefreshGate());

  useEffect(() => {
    let mounted = true;
    let offRelease: (() => void) | null = null;
    let offError: (() => void) | null = null;
    const sid = sessionId ?? "";
    // ExoPlayer's onPlayerError finishes the Activity, which in turn fires
    // the "release" event below. While we're attempting recovery we DON'T
    // want that release to bubble up as a navigation/exit — we'll relaunch
    // the Activity ourselves.
    let recovering = false;

    void (async () => {
      // Subscribe BEFORE start so the very first event (rare error during
      // setup) isn't missed.
      offRelease = await onNativeRelease(() => {
        if (!mounted) return;
        if (recovering) return;
        // Defense in depth — the Activity's onDestroy already emitted this
        // event natively, so the slot is logically gone. We still POST the
        // HTTP release as a redundant guarantee in case the WebView outlives
        // the Activity briefly. fetch with keepalive completes in the
        // background even as the page unmounts.
        if (sid) {
          void apiFetch(apiUrl(`/iptv/stream/release/${sid}`), {
            method: "POST",
            keepalive: true,
          }).catch(() => undefined);
        }
        onNativeExit?.();
      });
      offError = await onNativeError((err) => {
        if (!mounted) return;
        const kind: "manifest" | "media" | "network" =
          err.kind.includes("HTTP") || err.kind.includes("NETWORK")
            ? "network"
            : err.kind.includes("FORMAT") || err.kind.includes("DECODER")
              ? "media"
              : "manifest";

        // ERROR_CODE_IO_BAD_HTTP_STATUS after ~1hr is the fingerprint of
        // upstream signed-token expiry. Try refresh + Activity relaunch
        // before falling through to LivePage's full reacquire (which would
        // preempt the slot and trigger a fresh "Acquiring stream slot…" UI).
        if (kind === "network" && sid && refreshGateRef.current.shouldAttempt()) {
          recovering = true;
          void (async () => {
            const result = await refreshIptvSession(sid);
            if (!mounted) {
              recovering = false;
              return;
            }
            if (result === "ok") {
              try {
                await startNativeIptv({
                  src: apiUrl(src),
                  sessionId: sid,
                  title: title ?? "Live",
                });
                if (!mounted) {
                  // User navigated away during the refresh+restart window.
                  // Tear down the orphan Activity we just spawned — without
                  // this, it lands on top of whatever page they're now on
                  // and the slot leaks until the 5-min idle reaper sweeps.
                  recovering = false;
                  void stopNativeIptv();
                  return;
                }
                recovering = false;
                return;
              } catch {
                /* relaunch failed — fall through */
              }
            }
            recovering = false;
            onFatalError?.(kind);
          })();
          return;
        }
        onFatalError?.(kind);
      });
      if (!mounted) {
        offRelease?.();
        offError?.();
        return;
      }
      try {
        await startNativeIptv({
          src: apiUrl(src),
          sessionId: sid,
          title: title ?? "Live",
        });
      } catch {
        // start failure → propagate as manifest error so LivePage can refetch
        onFatalError?.("manifest");
      }
    })();

    return () => {
      mounted = false;
      offRelease?.();
      offError?.();
      void stopNativeIptv();
      // Belt-and-suspenders release on React unmount, in case the user
      // navigated away via a path that didn't pass through Activity.onDestroy
      // (e.g. WebView hot-reload, app backgrounded by Home button).
      if (sid) {
        void apiFetch(apiUrl(`/iptv/stream/release/${sid}`), {
          method: "POST",
          keepalive: true,
        }).catch(() => undefined);
      }
    };
  }, [src, sessionId, title, onFatalError, onNativeExit]);

  // The native player draws fullscreen on a SurfaceView OVER the WebView, so
  // there's nothing for React to render here — but we keep a 16:9 black
  // placeholder so the page layout doesn't shift while the Activity is up.
  return (
    <div
      className="w-full overflow-hidden rounded-lg bg-black"
      style={{ aspectRatio: "16 / 9" }}
      aria-label={title ?? "IPTV player"}
    />
  );
}
