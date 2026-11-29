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
  refreshNativeIptv,
  startNativeIptv,
  stopNativeIptv,
} from "@/plugins/iptv-native";

type IptvFatalErrorKind = "manifest" | "media" | "network";
type IptvFatalErrorHandler = (
  kind: IptvFatalErrorKind,
  options?: { reacquire?: boolean; remount?: boolean },
) => void;

interface IptvPlayerProps {
  src: string;
  sessionId?: string | null;
  posterUrl?: string;
  title?: string;
  onFatalError?: IptvFatalErrorHandler;
  /** Native-only: the native player Activity dismissed itself (back, error,
   * or external broadcast). Caller (LivePage) should `navigate('/live')` so
   * React Router unmounts the page and the cleanup chain finishes cleanly. */
  onNativeExit?: () => void;
  /** Recovery epoch bumped by LivePage on every fatal error. Browser path
   * uses this as the React `key` (full remount → fresh hls.js). Native
   * path uses it as an imperative trigger to send ACTION_REFRESH to the
   * running Activity (in-place re-prepare, no Surface teardown — Pi 4
   * Mesa allocator can't survive Surface destroy+recreate cycles).
   * Optional for backward compat with callers that pre-date this. */
  playerEpoch?: number;
  /** Native-only: LivePage is showing reconnect UI — speed up dead-Activity
   * watchdog so fullscreen ExoPlayer relaunches promptly after recovery. */
  recoveryActive?: boolean;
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

function triggerLivePageReacquire(
  onFatalError: IptvFatalErrorHandler | undefined,
  kind: IptvFatalErrorKind,
) {
  // Native keeps the Activity mounted — playerEpoch remount is browser-only.
  onFatalError?.(kind, {
    reacquire: true,
    remount: !isNative(),
  });
}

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

// Refresh budget: 1 attempt in a 30s rolling window.
//
// Tightened from the old 3-in-60s after we observed that during a
// provider 458 cascade, the first refresh almost never recovers in
// place — subsequent attempts are wasted seconds during which the
// user stares at a frozen frame. The backend already absorbs short
// transients (≤12s) via stale-serve; if a refresh hits this code path,
// the backend's stale window has already been exhausted, so the right
// move is one quick attempt then hand off to the hard-reset path
// (release + LivePage refetch + fullscreen exit). 30s window means a
// stable session refills the budget faster — token-expiry recovery
// at the 1hr mark still works smoothly.
const REFRESH_WINDOW_MS = 30_000;
const REFRESH_BUDGET = 1;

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

// Best-effort fullscreen exit. Covers the three APIs we actually
// support (W3C standard, WebKit-prefixed for older Safari, iOS
// per-video webkitExitFullscreen). Awaiting the standard promise
// lets the caller block briefly so the user sees the rail + Reconnecting
// state INSTEAD of a frozen fullscreen frame for one extra React tick.
// Catches every rejection — fullscreen exit can fail benignly (not in
// fullscreen, no permission, browser doesn't support the call) and
// those failures should never block the recovery flow.
async function safeExitFullscreen(): Promise<void> {
  if (typeof document === "undefined") return;
  const doc = document as Document & {
    webkitFullscreenElement?: Element | null;
    webkitExitFullscreen?: () => Promise<void> | void;
  };
  try {
    if (doc.fullscreenElement && typeof document.exitFullscreen === "function") {
      await document.exitFullscreen();
      return;
    }
    if (doc.webkitFullscreenElement && typeof doc.webkitExitFullscreen === "function") {
      const r = doc.webkitExitFullscreen();
      if (r && typeof (r as Promise<void>).catch === "function") {
        await (r as Promise<void>).catch(() => undefined);
      }
      return;
    }
    // iOS Safari native-video fullscreen lives on the <video> element
    // itself; we don't have a ref at module scope, so the caller is
    // responsible for that path. (BrowserIptvPlayer handles it inline
    // in the unmount cleanup — when React removes the <video>, iOS
    // auto-exits its native fullscreen player.)
  } catch {
    /* ignore — caller proceeds with recovery regardless */
  }
}

// Fire-and-forget release. sendBeacon is the right call here because:
//   1. It's queued by the browser even if the page is mid-tear-down;
//   2. It doesn't block the next thing we do (LivePage refetch);
//   3. It can't be aborted by a subsequent navigation.
// On the backend, this triggers soft-release — the session goes into
// the 30s abandon window, and when the LivePage refetch arrives the
// resume path clears the stale m3u8 cache (per slot.acquire's
// `resumed_from_abandon` branch). That cache-clear is the load-bearing
// piece: without it, the same poisoned playlist would be served back
// to the freshly-mounted hls.js and the loop continues.
// Hard-reset orchestrator: the user-visible "the stream gave up, retry it
// cleanly" path. Three steps in this exact order, because the order
// matters for what the user sees:
//
//   1. **Exit fullscreen first.** If we hand off to LivePage before
//      exiting, the user sees a frozen fullscreen frame for one extra
//      React render (LivePage decides "isAutoRetrying" only after its
//      next setState lands). Awaiting the standard exit promise blocks
//      until the browser has actually torn the fullscreen element down.
//   2. **Soft-release the slot.** On the backend, this marks the
//      session abandoned; when LivePage's refetch arrives, the resume
//      path clears the stale m3u8 cache so the new attempt isn't
//      handed the same poisoned playlist. Also frees the slot for
//      cross-device cooperation while the recovery is in flight.
//   3. **Surface to LivePage** via onFatalError. LivePage's auto-retry
//      backoff (1s / 2s / 4s) takes over from here — its
//      `isAutoRetrying` state swaps the JSX from <IptvPlayer> to
//      <ReconnectingState>, which unmounts hls.js cleanly.
async function runHardReset(args: {
  sessionId: string | null | undefined;
  kind: IptvFatalErrorKind;
  hardResetGuard: { current: boolean };
  onFatalError?: IptvFatalErrorHandler;
}): Promise<void> {
  await safeExitFullscreen();
  // Do NOT release here — idempotent acquire reuses the same session.
  // Releasing before refetch soft-released the slot mid-recovery and
  // re-authenticated against the provider on every hls.js fatal,
  // manufacturing the 403/458 storms observed during live sports.
  args.onFatalError?.(args.kind, { reacquire: true });
  args.hardResetGuard.current = false;
}

// Network-error recovery: try one quick token-refresh in place (the
// only failure mode where the player can resume without a full re-
// acquire) and fall back to the hard-reset path on anything that
// doesn't succeed cleanly. Lives at module scope so the BrowserIptv
// effect doesn't grow another inline async closure.
async function runNetworkRecovery(args: {
  sessionId: string | null | undefined;
  hlsRef: { current: Hls | null };
  refreshGate: { shouldAttempt: () => boolean };
  hardResetGuard: { current: boolean };
  onFatalError?: IptvFatalErrorHandler;
}): Promise<void> {
  const { sessionId, hlsRef, refreshGate, hardResetGuard, onFatalError } = args;
  if (sessionId && refreshGate.shouldAttempt()) {
    const result = await refreshIptvSession(sessionId);
    if (result === "ok") {
      // Token refreshed in place — resume hls.js and clear the
      // re-entrancy guard so a future independent error can run the
      // recovery chain again.
      hlsRef.current?.startLoad();
      hardResetGuard.current = false;
      return;
    }
    if (result === "upstream_busy") {
      // Provider cooldown — remounting or re-acquiring would hammer
      // auth endpoints. Let hls.js retry the existing hls src; backend
      // stale-serves during decay.
      hlsRef.current?.startLoad();
      hardResetGuard.current = false;
      return;
    }
    // result is "needs_reacquire" | "error" — fall through to hard reset.
  }
  await runHardReset({ sessionId, kind: "network", hardResetGuard, onFatalError });
}

export function IptvPlayer(props: IptvPlayerProps): ReactNode {
  // The dispatch lives at the top so the rest of the file can be read as two
  // independent components. Native side has zero dependence on hls.js / DOM
  // <video>; browser side has zero dependence on the Capacitor plugin.
  //
  // playerEpoch behaves DIFFERENTLY per platform — that's intentional:
  //   • Browser: applied as React `key`. hls.js destroy+recreate is cheap
  //     and a full remount is the simplest "kick the engine" recovery.
  //   • Native: passed as a regular prop. The internal effect dispatches
  //     ACTION_REFRESH to the running Activity so the Surface stays alive
  //     across recovery cycles. On Pi 4 / LineageOS rpi4_tv the Mesa GBM
  //     graphics allocator SIGABRTs on rapid Surface destroy+recreate and
  //     takes our app down with it; key-remounting on native is therefore
  //     the wrong move regardless of how cheap React thinks it is.
  if (isNative()) return <NativeIptvPlayer {...props} />;
  return (
    <BrowserIptvSessionShell sessionId={props.sessionId}>
      <BrowserIptvPlayer {...props} key={props.playerEpoch ?? 0} />
    </BrowserIptvSessionShell>
  );
}

/** Holds slot-release across hls.js recovery remounts (`playerEpoch` key
 * bumps). Without this, every fatal error → epoch remount → release
 * beacon → soft_release → abandon_grace → full re-acquire storm. */

// Deferred unmount-release timers, keyed by session id. An immediate
// remount of the SAME session (React StrictMode's dev double-mount, or
// any future remount above the shell) cancels the pending beacon —
// observed 2026-07-19 on the Vite dev server: StrictMode's synthetic
// unmount fired the release ~3-6s into every browser session, the
// reaper hard-killed it 30s later mid-playback, and the player
// re-acquired on a ~40s loop (the "heavy buffering").
const _pendingUnmountReleases = new Map<string, ReturnType<typeof setTimeout>>();
// Long enough for any remount cycle to land, short enough to stay
// within the "release within ~1s of leaving a channel" contract's
// spirit (the provider's session counter decays in 30-60s regardless).
const _UNMOUNT_RELEASE_DELAY_MS = 1_200;
// Hidden-tab release: first check after 5s, then keep re-checking while
// the video is still audibly playing (backgrounded-tab listening is a
// legit mode — releasing mid-listen kills the stream the user can hear).
const _HIDDEN_RELEASE_DELAY_MS = 5_000;
const _HIDDEN_RECHECK_MS = 15_000;

function _videoActivelyPlaying(): boolean {
  const v = document.querySelector("video");
  return v !== null && !v.paused && !v.ended && v.readyState >= 2;
}

function BrowserIptvSessionShell({
  sessionId,
  children,
}: {
  sessionId: string | null | undefined;
  children: ReactNode;
}): ReactNode {
  useEffect(() => {
    if (!sessionId) return;
    // Same session remounting — cancel its pending unmount beacon.
    const pendingUnmount = _pendingUnmountReleases.get(sessionId);
    if (pendingUnmount) {
      clearTimeout(pendingUnmount);
      _pendingUnmountReleases.delete(sessionId);
    }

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

    const onHiddenTimer = () => {
      pendingHidden = null;
      if (released || document.visibilityState !== "hidden") return;
      if (_videoActivelyPlaying()) {
        // User backgrounded the tab but playback continues (audio).
        // Keep the session; re-check in case playback stops later.
        pendingHidden = setTimeout(onHiddenTimer, _HIDDEN_RECHECK_MS);
        return;
      }
      release();
    };

    const onVisibilityChange = () => {
      if (released) return;
      if (document.visibilityState === "hidden") {
        pendingHidden ??= setTimeout(onHiddenTimer, _HIDDEN_RELEASE_DELAY_MS);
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
      if (released) return;
      // Defer the unmount beacon so an immediate same-session remount
      // (StrictMode, epoch churn above the shell) can cancel it. A true
      // channel-leave fires it _UNMOUNT_RELEASE_DELAY_MS later; a tab
      // close in that window is covered by the backend idle reaper.
      const t = setTimeout(() => {
        _pendingUnmountReleases.delete(sessionId);
        release();
      }, _UNMOUNT_RELEASE_DELAY_MS);
      _pendingUnmountReleases.set(sessionId, t);
    };
  }, [sessionId]);

  return children;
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
  // Re-entrancy guard. hls.js can fire multiple fatal ERROR events in
  // quick succession on a single underlying failure (e.g. manifest 4xx
  // + a level-load 4xx racing); without this, each one would queue a
  // hard-reset, doubling the release/refetch traffic and racing the
  // backend's slot-acquire idempotency window. Reset on every effect
  // (re-)mount so a fresh hls.js instance starts clean.
  const hardResetInProgressRef = useRef(false);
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
        // Live-edge distance in TARGET-DURATION COUNTS, not absolute
        // seconds (2026-07-19 stutter fix). The provider's live streams
        // run 10-13s segments; the old absolute `liveSyncDuration: 6`
        // parked playback INSIDE the newest segment, so every manifest
        // jitter or slow segment stalled the video, and the old
        // `liveMaxLatencyDuration: 20` (< 2 target durations) forced a
        // catch-up seek after any stall — visible jump + rebuffer.
        // 3 target durations of cushion (~30s behind live) rides out
        // provider flaps invisibly; the wide max keeps hls.js from ever
        // force-seeking during recovery (latency drains back down via
        // playback-rate nudging instead).
        liveSyncDurationCount: 3,
        liveMaxLatencyDurationCount: 10,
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
        // Retry policy. Live IPTV recovery is owned by our backend (12s
        // of stale-serve absorbs the common short transients) + the
        // hard-reset path below. If hls.js sees a fatal error from
        // /iptv/stream/live, the backend's stale window is ALREADY
        // exhausted — extra in-loader retries are wasted seconds during
        // which the user sees a frozen frame. One retry on manifest /
        // level errors is enough to ride out a one-shot connection
        // hiccup without papering over a real outage.
        manifestLoadingMaxRetry: 1,
        levelLoadingMaxRetry: 1,
        // Fragment retries left a bit higher: a single 410 from the
        // segment proxy means token-expired and is recoverable via the
        // refresh path; quick fragment retries can also mask a stall
        // on one segment without firing a fatal NETWORK_ERROR.
        fragLoadingMaxRetry: 3,
      });
      hls.loadSource(src);
      hls.attachMedia(video);
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return;
        // Re-entrancy guard. hls.js may fire multiple fatal ERROR
        // events for what is logically one underlying failure (manifest
        // + level + frag all surfacing the same upstream death). The
        // first one starts the hard-reset chain; subsequent events get
        // swallowed so we don't double-release / double-refetch.
        if (hardResetInProgressRef.current) return;
        hardResetInProgressRef.current = true;

        // NETWORK_ERROR is the one we have an in-place recovery for
        // (signed-token expiry at the ~1hr mark, masked behind a
        // /iptv/stream/refresh call). MEDIA / other errors go straight
        // to the hard-reset path — no useful in-place retry.
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
          void runNetworkRecovery({
            sessionId,
            hlsRef,
            refreshGate: refreshGateRef.current,
            hardResetGuard: hardResetInProgressRef,
            onFatalError,
          });
          return;
        }
        const kind = data.type === Hls.ErrorTypes.MEDIA_ERROR ? "media" : "manifest";
        void runHardReset({ sessionId, kind, hardResetGuard: hardResetInProgressRef, onFatalError });
      });
      hlsRef.current = hls;
      return () => {
        hls.destroy();
        hlsRef.current = null;
        refreshGateRef.current.reset();
        hardResetInProgressRef.current = false;
      };
    }

    video.src = src;
  }, [src, onFatalError]);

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

// Loop guard: bound how often the auto-resume chain (release → onFatalError
// → playerEpoch bump → recreatePlayer / new Activity) can fire when each
// recovery attempt fails fast. Without this, a Pi-side decoder wedge or
// persistent upstream block produces an infinite blackscreen-then-relaunch
// cycle — every refetch succeeds (backend is healthy and gives a fresh
// session), so the LivePage acquire-budget never trips, and the JS-side
// refresh budget only covers the `network`-kind path. This gate covers
// ALL kinds of fast recovery failures.
//
// Budget = 10 (was 3). Reason: v36+ added an ExoPlayer-level fail-fast
// LoadErrorHandlingPolicy that surfaces 409 + 404 (manifest) responses
// in ~500ms instead of ~20-30s. Combined with v35's RECREATE_GIVEUP
// fast-fail in the Activity, recovery cycles now fire at 300-700ms each
// instead of 5-10s each — and 3 cycles burn through the budget in well
// under 2 seconds, which is FASTER than LivePage's refetch can land its
// circuit_open result and render ReconnectingState. Result: budget
// exhausts BEFORE the user sees the recovery UI, onNativeExit kicks
// them to /live, and the auto-retry countdown they were supposed to
// see never appears. 10-in-60s gives roughly 5-10 seconds of leeway
// for the LivePage refetch chain to flip `isAutoRetrying = true` and
// naturally unmount IptvPlayer — at which point the JS `mounted` flag
// flips false and cycles stop without anyone needing to navigate away.
//
// Budget-exhaust behavior: just `return;` silently (see tryAutoResume).
// Calling onNativeExit changes the URL to `/live`, which removes the
// streamId from LivePage's route params and prevents ReconnectingState
// from rendering. Better to do nothing and let the in-flight refetch's
// circuit_open=true response drive the natural state transition.
const NATIVE_LAUNCH_FAILURE_BUDGET = 6;
const NATIVE_LAUNCH_FAILURE_WINDOW_MS = 60_000;
// Minimum gap between LivePage GET /stream/live re-acquires escalated
// from native recovery. Prevents the provider 458 storm that froze
// playback when segment-410 → refresh fail → re-acquire loop fired
// every ExoPlayer Init/Release cycle (~2-3s on Pi).
const NATIVE_REACQUIRE_MIN_GAP_MS = 15_000;
// Brief pause after stopNativeIptv so the old Activity's ExoPlayer
// stops polling the previous session before we bind a new one.
const NATIVE_SWITCH_SETTLE_MS = 250;
// When the native Activity has died (black placeholder) but we're still
// on the channel page, poll this often to refresh + relaunch.
const NATIVE_DEAD_ACTIVITY_WATCHDOG_MS = 30_000;

function NativeIptvPlayer({
  src,
  sessionId,
  title,
  onFatalError,
  onNativeExit,
  playerEpoch,
  recoveryActive,
}: IptvPlayerProps): ReactNode {
  // Persist the refresh budget across effect re-runs. If kept inside
  // useEffect, an unrelated dep ref change (e.g. a new useCallback identity
  // for onFatalError when LivePage's `acquire` query state shifts) would
  // re-create the gate and silently reset the 3-attempts-in-60s cap.
  const refreshGateRef = useRef(makeRefreshGate());

  // Shared launch-failure window across error handler + release fallbacks.
  // Each path that would trigger an auto-relaunch consults this gate and
  // bails to onNativeExit if exceeded.
  const launchFailuresRef = useRef<number[]>([]);
  const lastReacquireAtRef = useRef(0);
  const switchGenerationRef = useRef(0);

  // Latest prop values exposed to the mount-once lifecycle effect's
  // closures. Without these the cleanup + native event handlers would
  // capture stale values from the first mount; the lifecycle effect
  // doesn't re-run on prop changes (it's deliberately `[]` deps) so the
  // closures need a stable bridge to "current" state. Synced at top of
  // every render via the layout effect below — runs before the lifecycle
  // effect on the initial mount and before all reactive effects on
  // subsequent renders.
  const srcRef = useRef(src);
  const sidRef = useRef(sessionId ?? "");
  const titleRef = useRef(title);
  const onFatalErrorRef = useRef(onFatalError);
  const onNativeExitRef = useRef(onNativeExit);
  srcRef.current = src;
  sidRef.current = sessionId ?? "";
  titleRef.current = title;
  onFatalErrorRef.current = onFatalError;
  onNativeExitRef.current = onNativeExit;

  // Whether the native Activity is currently alive. Goes true after
  // startNativeIptv resolves, goes false on every release event. Used
  // by the source-change + epoch-refresh effects below to decide
  // between in-place broadcasts (Activity alive — keeps Surface alive,
  // dodges Pi 4 Mesa allocator crash) and a fresh startNativeIptv
  // (Activity dead — must launch a new one).
  const activityAliveRef = useRef(false);

  // Reset the per-channel budget when the user (or a refetch) actually
  // changes channels. `src` is constant per (streamId, profile) — so it
  // changes only on channel-switch, NOT on session-only refetches.
  useEffect(() => {
    launchFailuresRef.current = [];
  }, [src]);

  // Mount-once lifecycle. Starts the Activity, registers native event
  // listeners, and tears down on TRUE component unmount (navigation
  // away, page unmount). Source changes (channel switch) and recovery
  // cycles (playerEpoch bumps) are handled by the reactive effects
  // below — they dispatch broadcasts to the running Activity so the
  // Surface stays alive across those events. This is load-bearing on
  // Pi 4 / LineageOS rpi4_tv where the Mesa GBM graphics allocator
  // service SIGABRTs (fdsan fd-ownership violation in Parcel
  // marshaling) on rapid Surface destroy+recreate cycles, killing our
  // app. Keeping the Activity single-instance across all in-channel
  // recovery + channel-switch events eliminates the crash trigger.
  useEffect(() => {
    let mounted = true;
    let offRelease: (() => void) | null = null;
    let offError: (() => void) | null = null;
    // ExoPlayer's onPlayerError finishes the Activity, which in turn
    // fires the "release" event below. While we're attempting recovery
    // we DON'T want that release to bubble up as a navigation/exit —
    // we'll re-prepare / relaunch the Activity ourselves.
    let recovering = false;

    // Loop guard. Every auto-resume path funnels through this so the
    // chain `Activity error → onFatalError → playerEpoch + refetch →
    // recreatePlayer / new Activity → same error` can't run forever.
    //
    // On budget exhaust we DON'T navigate to /live (the prior
    // behavior). Reason: in v36+ recovery cycles fire in ~500ms each
    // thanks to ExoPlayer's fail-fast on 409/404. The LivePage refetch
    // from cycle 1's onFatalError is still in flight (~200-500ms RTT)
    // when budget exhausts on cycle 4. If we navigate to /live at that
    // moment, streamId clears, the JSX renders EmptyMainDesktopOnly,
    // and the eventual refetch result (409 with circuit_open=true)
    // never has a chance to flip `isAutoRetrying = true` → no
    // ReconnectingState countdown UI for the user, just a sudden
    // bounce-back to the channel rail. Instead, return silently —
    // the in-flight refetch will land, error-state propagates to
    // LivePage's JSX, ReconnectingState renders with the live
    // retry_after_s countdown the backend handed us, IptvPlayer
    // unmounts cleanly, this NativeIptvPlayer's `mounted` flag flips
    // false on its cleanup, and any further onNativeError /
    // onNativeRelease handlers no-op because of `if (!mounted) return`.
    // The cycle terminates naturally at the React layer instead of
    // through an aggressive URL change.
    const escalateToLivePageReacquire = (
      kind: "manifest" | "media" | "network",
    ) => {
      const now = Date.now();
      if (now - lastReacquireAtRef.current < NATIVE_REACQUIRE_MIN_GAP_MS) {
        return;
      }
      lastReacquireAtRef.current = now;
      triggerLivePageReacquire(onFatalErrorRef.current, kind);
    };

    // Tiered recovery — strict separation of concerns:
    //   Tier 1: POST /refresh (re-mint / re-auth, keeps slot)
    //   Tier 2: GET /stream/live via LivePage (new session, no Activity thrash)
    // Never relaunch ExoPlayer on the same dead session without tier 1 first.
    const runTieredRecovery = async (
      kind: "manifest" | "media" | "network",
    ) => {
      if (!mounted) return;
      const sid = sidRef.current;
      if (!sid) return;

      if (kind === "media") {
        // Decoder/codec wedge — one in-place reload at most; no slot churn.
        if (activityAliveRef.current) {
          await refreshNativeIptv(sid);
        }
        return;
      }

      if (refreshGateRef.current.shouldAttempt()) {
        recovering = true;
        const result = await refreshIptvSession(sid);
        recovering = false;
        if (!mounted) return;

        if (result === "ok") {
          launchFailuresRef.current = [];
          if (activityAliveRef.current) {
            await refreshNativeIptv(sid);
          } else {
            try {
              await startNativeIptv({
                src: apiUrl(srcRef.current),
                sessionId: sid,
                title: titleRef.current ?? "Live",
              });
              activityAliveRef.current = true;
            } catch {
              escalateToLivePageReacquire(kind);
            }
          }
          return;
        }
        if (result === "upstream_busy") {
          // LivePage owns the circuit-open countdown. Do NOT schedule
          // more POST /refresh calls — that was the auth-host storm
          // (11 hosts every 15s on top of LivePage's 30s acquire).
          escalateToLivePageReacquire(kind);
          return;
        }
        // needs_reacquire | error → full re-acquire, not Activity relaunch.
        escalateToLivePageReacquire(kind);
        return;
      }

      escalateToLivePageReacquire(kind);
    };

    const tryAutoResume = (kind: "manifest" | "media" | "network") => {
      if (!mounted) return;
      const now = Date.now();
      launchFailuresRef.current = launchFailuresRef.current.filter(
        (t) => now - t < NATIVE_LAUNCH_FAILURE_WINDOW_MS,
      );
      launchFailuresRef.current.push(now);
      if (launchFailuresRef.current.length > NATIVE_LAUNCH_FAILURE_BUDGET) {
        escalateToLivePageReacquire(kind);
        return;
      }
      void runTieredRecovery(kind);
    };

    const relaunchNativePlayer = async (sid: string, reason: string) => {
      if (!mounted) return false;
      try {
        if (activityAliveRef.current) {
          await refreshNativeIptv(sid);
          return true;
        }
        await startNativeIptv({
          src: apiUrl(srcRef.current),
          sessionId: sid,
          title: titleRef.current ?? "Live",
        });
        activityAliveRef.current = true;
        return true;
      } catch {
        console.warn(`[NativeIptvPlayer] relaunch failed (${reason})`);
        return false;
      }
    };

    void (async () => {
      // Subscribe BEFORE start so the very first event (rare error
      // during setup) isn't missed.
      offRelease = await onNativeRelease((evt) => {
        if (!mounted) return;
        // Filter: ignore release events for OTHER Activities (e.g. an
        // old Activity finishing late after a sibling lifecycle has
        // started a new one).
        const currentSid = sidRef.current;
        if (currentSid && evt.sessionId && evt.sessionId !== currentSid) return;
        if (recovering) return;
        // Activity is gone — next source/epoch effect will need to
        // relaunch, not just broadcast.
        activityAliveRef.current = false;

        const reason = evt.reason;
        const isErrorClass =
          reason === "error" ||
          reason === "stall_giveup" ||
          reason === "cold_start_timeout";

        // Only HTTP-release the slot on user/navigation exits — NOT on
        // error-recovery finishes. Releasing here soft-released the
        // session mid-recovery while ExoPlayer was still polling the
        // same session_id (observed 2026-07-01: iptv_slot_soft_released
        // during reacquire → abandon_grace_expired → black screen).
        const shouldReleaseSlot =
          !isErrorClass && reason !== "paused";
        if (shouldReleaseSlot && currentSid) {
          void apiFetch(apiUrl(`/iptv/stream/release/${currentSid}`), {
            method: "POST",
            keepalive: true,
          }).catch(() => undefined);
        }

        // (1) Truly user-initiated termination → exit to /live.
        if (reason === "unknown" || reason === "stopped_by_js") {
          onNativeExitRef.current?.();
          return;
        }

        // (2) stall_giveup: native exhausted in-Activity recovery budget
        // (often decode/codec on Pi). Wait for codec teardown, refresh
        // the upstream token, then relaunch — NOT an immediate relaunch
        // that re-faults the same decoder and trips the reconnect overlay.
        if (reason === "stall_giveup") {
          recovering = true;
          const sid = currentSid;
          setTimeout(() => {
            void (async () => {
              if (!mounted || !sid) {
                recovering = false;
                return;
              }
              await refreshIptvSession(sid);
              if (!mounted) return;
              await new Promise((r) => setTimeout(r, 1800));
              if (!mounted) return;
              const ok = await relaunchNativePlayer(sid, "stall_giveup_recovery");
              recovering = false;
              if (!ok && mounted) tryAutoResume("manifest");
            })();
          }, 400);
          return;
        }

        // (3) Error-class: Activity died during recovery — relaunch now
        // instead of waiting for a later epoch bump with a stale src.
        if (isErrorClass) {
          tryAutoResume("manifest");
          return;
        }

        // (3) System paused the Activity (HDMI handshake, GMS
        // notification flash, thermal blip). Could also mean the
        // user actually backgrounded the app. Defer 300ms so the
        // WebView's visibility transition has time to resolve, then
        // route on document.visibilityState.
        if (reason === "paused") {
          setTimeout(() => {
            if (!mounted) return;
            const isForeground =
              typeof document !== "undefined" &&
              document.visibilityState === "visible";
            if (isForeground) {
              tryAutoResume("manifest");
            } else {
              onNativeExitRef.current?.();
            }
          }, 300);
          return;
        }

        // (4) Any other reason (ended, no_src, future ones): auto-resume.
        tryAutoResume("manifest");
      });
      offError = await onNativeError((err) => {
        if (!mounted) return;
        const kind: "manifest" | "media" | "network" =
          err.kind.includes("HTTP") || err.kind.includes("NETWORK")
            ? "network"
            : err.kind.includes("FORMAT") || err.kind.includes("DECODER")
              ? "media"
              : "manifest";
        void runTieredRecovery(kind);
      });
      if (!mounted) {
        offRelease?.();
        offError?.();
        return;
      }
      try {
        await startNativeIptv({
          src: apiUrl(srcRef.current),
          sessionId: sidRef.current,
          title: titleRef.current ?? "Live",
        });
        activityAliveRef.current = true;
      } catch {
        // start failure → propagate as manifest error so LivePage can refetch
        tryAutoResume("manifest");
      }
    })();

    return () => {
      mounted = false;
      offRelease?.();
      offError?.();
      const finalSid = sidRef.current;
      // True unmount only — navigation away / channel page left.
      void stopNativeIptv(finalSid);
      if (finalSid) {
        void apiFetch(apiUrl(`/iptv/stream/release/${finalSid}`), {
          method: "POST",
          keepalive: true,
        }).catch(() => undefined);
      }
      activityAliveRef.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- intentionally
    // mount-once; refs above bridge to current prop values.
  }, []);

  // Release the backend slot when the session id changes (channel switch
  // or re-acquire minted a new id). Do NOT tie this to component unmount —
  // LivePage briefly unmounting IptvPlayer during acquire refetch was
  // POSTing /release mid-recovery (observed soft_release at 6.1s → black
  // screen). True navigation-away release lives in the mount-once cleanup.
  const prevSidForReleaseRef = useRef(sessionId ?? "");
  const isFirstReleaseSync = useRef(true);
  useEffect(() => {
    if (isFirstReleaseSync.current) {
      isFirstReleaseSync.current = false;
      prevSidForReleaseRef.current = sessionId ?? "";
      return;
    }
    const newSid = sessionId ?? "";
    const oldSid = prevSidForReleaseRef.current;
    prevSidForReleaseRef.current = newSid;
    if (!oldSid || oldSid === newSid) return;
    void apiFetch(apiUrl(`/iptv/stream/release/${oldSid}`), {
      method: "POST",
      keepalive: true,
    }).catch(() => undefined);
  }, [sessionId]);

  // Reactive: channel switch — stop old ExoPlayer polls BEFORE binding
  // the new session. In-place switchSource left the old session polling
  // while LivePage's acquire returned a new session_id (race → 410 loop).
  const prevSidForSwitchRef = useRef(sessionId ?? "");
  const isFirstSwitchSync = useRef(true);
  useEffect(() => {
    if (isFirstSwitchSync.current) {
      isFirstSwitchSync.current = false;
      prevSidForSwitchRef.current = sessionId ?? "";
      return;
    }
    const newSid = sessionId ?? "";
    const oldSid = prevSidForSwitchRef.current;
    prevSidForSwitchRef.current = newSid;
    if (!newSid || oldSid === newSid) return;

    const gen = ++switchGenerationRef.current;
    launchFailuresRef.current = [];
    refreshGateRef.current.reset();

    void (async () => {
      if (oldSid) {
        await stopNativeIptv(oldSid);
        activityAliveRef.current = false;
        await new Promise((r) => setTimeout(r, NATIVE_SWITCH_SETTLE_MS));
      }
      if (gen !== switchGenerationRef.current) return;
      try {
        await startNativeIptv({
          src: apiUrl(src),
          sessionId: newSid,
          title: title ?? "Live",
        });
        activityAliveRef.current = true;
      } catch {
        onFatalErrorRef.current?.("manifest", { remount: false });
      }
    })();
  }, [src, sessionId]);

  // Reactive: playerEpoch bumps from LivePage after recovery success.
  // Prefer in-place ACTION_REFRESH when Activity is alive (no second
  // fullscreen). Only startNativeIptv when Activity died during the
  // outage. Never POST /refresh here — LivePage already re-acquired.
  const isFirstEpochSync = useRef(true);
  useEffect(() => {
    if (isFirstEpochSync.current) {
      isFirstEpochSync.current = false;
      return;
    }
    const sid = sidRef.current;
    if (!sid) return;
    void (async () => {
      if (activityAliveRef.current) {
        await refreshNativeIptv(sid);
        return;
      }
      try {
        await startNativeIptv({
          src: apiUrl(srcRef.current),
          sessionId: sid,
          title: titleRef.current ?? "Live",
        });
        activityAliveRef.current = true;
      } catch {
        onFatalErrorRef.current?.("manifest", { remount: false });
      }
    })();
  }, [playerEpoch]);

  // Reactive: Activity died but we're still mounted (black placeholder).
  // During LivePage recovery overlays, do NOT spam POST /refresh — that
  // re-walked auth hosts on top of the acquire retry loop. Just wait;
  // LivePage's pendingNativeFullscreen epoch bump relaunches once.
  useEffect(() => {
    if (recoveryActive) return;
    const runWatchdog = () => {
      const sid = sidRef.current;
      if (!sid || activityAliveRef.current) return;
      if (
        typeof document !== "undefined" &&
        document.visibilityState !== "visible"
      ) {
        return;
      }
      void (async () => {
        const result = await refreshIptvSession(sid);
        if (result === "ok") {
          try {
            await startNativeIptv({
              src: apiUrl(srcRef.current),
              sessionId: sid,
              title: titleRef.current ?? "Live",
            });
            activityAliveRef.current = true;
          } catch {
            onFatalErrorRef.current?.("manifest", { remount: false });
          }
        } else if (result === "needs_reacquire" || result === "upstream_busy") {
          triggerLivePageReacquire(onFatalErrorRef.current, "network");
        }
      })();
    };
    const id = setInterval(runWatchdog, NATIVE_DEAD_ACTIVITY_WATCHDOG_MS);
    return () => clearInterval(id);
  }, [recoveryActive]);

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
