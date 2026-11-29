// Native ExoPlayer hand-off for ad-free VOD playback (Android APK only).
//
// What this component does:
//   1) On mount, calls startNativeIptv({ src, mode: "vod" }) — the existing
//      plugin launches IptvPlayerActivity in VOD mode (PlayerView with the
//      D-pad-navigable controller bar instead of bare SurfaceView).
//   2) Subscribes to the plugin's release + error events.
//      • release → switches the page to a "tap to resume" state so the
//        user can relaunch the player without leaving the watch page.
//      • error → propagates a fatal kind to the parent, which usually
//        triggers a fresh re-extraction (refreshSource).
//   3) On unmount, broadcasts ACTION_STOP via stopNativeIptv() to dismiss
//      the Activity if the user navigates away while it's still up.
//      NO /iptv/stream/release POST — VOD has no upstream slot to free.
//
// Why a resume button instead of navigating away on release: pressing
// Back inside the Activity (Android's standard "exit fullscreen" gesture)
// finishes the Activity. Without an in-page resume affordance, the user
// is stuck staring at a black 16:9 box with no way back into the player.
// They asked for explicit resumability — this satisfies that.
//
// Lifecycle separation from NativeIptvPlayer (live IPTV) is intentional:
// no slot release, no token-expiry refresh loop, no STALL_NETWORK
// recovery. Mixing the logic risked regressing the live slot contract.

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { PlayIcon } from "@heroicons/react/24/solid";
import { apiUrl } from "@/lib/api-base";
import {
  onNativeError,
  onNativeRelease,
  startNativeIptv,
  stopNativeIptv,
  switchNativeIptvSource,
} from "@/plugins/iptv-native";

interface Props {
  /** Absolute m3u8 URL. Caller is responsible for apiUrl()-wrapping any
   * relative backend paths before passing them in. */
  src: string;
  title?: string;
  /** Fatal playback error — typically maps to the parent's refreshSource
   * so it can re-extract a fresh source. */
  onFatalError?: (kind: "manifest" | "media" | "network") => void;
  /** Optional. Called whenever the Activity dismisses for ANY reason
   * (back, error, completion, system kill). The component's internal
   * resume-button UI handles the common case where the user just wants
   * to relaunch — pass this prop only if the parent additionally wants
   * to react (e.g. navigate elsewhere on completion). */
  onNativeExit?: () => void;
}

export function NativeVodPlayer({
  src,
  title,
  onFatalError,
  onNativeExit,
}: Props): ReactNode {
  // When true, render the resume button instead of the black placeholder.
  // Flipped to true on the plugin's release event (Activity dismissed).
  // Flipped back to false when the user taps resume and we relaunch.
  const [showResume, setShowResume] = useState(false);

  // Tracks whether the Activity is currently mounted from OUR launch.
  // Set true after startNativeIptv resolves successfully; set false on
  // release event or stop. Used to gate switchSource (only valid when
  // a live Activity exists to switch).
  const activityAliveRef = useRef(false);

  // Stable refs for the latest callback props so launch() doesn't need to
  // re-create on every parent render — that would churn the useEffect
  // and re-run the listener subscription dance for no reason.
  const srcRef = useRef(src);
  const titleRef = useRef(title);
  const onFatalErrorRef = useRef(onFatalError);
  const onNativeExitRef = useRef(onNativeExit);
  useEffect(() => {
    srcRef.current = src;
    titleRef.current = title;
    onFatalErrorRef.current = onFatalError;
    onNativeExitRef.current = onNativeExit;
  });

  // In-place source switching. When the parent passes a new `src`
  // (e.g. user picks a different provider chip), we DON'T tear down
  // and re-launch the Activity — that's the crash pattern (codec
  // contention from two simultaneous ExoPlayer instances on Pi 4).
  // Instead, tell the running Activity to swap MediaItem in place:
  // player.stop() → setMediaItem(new) → prepare() → playWhenReady=true.
  // One codec instance throughout, no Activity teardown, no race.
  //
  // The parent MUST drop `key={src}` from <NativeVodPlayer> for this
  // to work — otherwise React would unmount us on every src change.
  // Cuevana-watch-page now passes a stable key (postId) instead.
  useEffect(() => {
    if (!activityAliveRef.current) return;
    void switchNativeIptvSource({
      src: apiUrl(src),
      sessionId: "",
      title: title ?? "Video",
    });
  }, [src, title]);

  // Launch the Activity. Used both for the initial mount-time launch and
  // for the resume-button click. Same `src` either way — VOD m3u8 URLs
  // don't have the same short-lived signing as live IPTV, so re-using
  // the URL after a brief Back-out works.
  const launch = useCallback(async () => {
    setShowResume(false);
    try {
      await startNativeIptv({
        src: apiUrl(srcRef.current),
        sessionId: "",
        title: titleRef.current ?? "Video",
        mode: "vod",
      });
      activityAliveRef.current = true;
    } catch {
      // Plugin rejected (e.g. missing src) — surface as a fatal so the
      // parent can refresh source. Show resume so the user has a
      // recovery affordance even if refresh isn't wired.
      setShowResume(true);
      onFatalErrorRef.current?.("manifest");
    }
  }, []);

  useEffect(() => {
    let mounted = true;
    let offRelease: (() => void) | null = null;
    let offError: (() => void) | null = null;

    void (async () => {
      // Subscribe BEFORE start so the very first event isn't missed.
      // Capacitor's bridge preserves error→release ordering because
      // Activity.finish() schedules onDestroy AFTER onPlayerError returns.
      offRelease = await onNativeRelease(() => {
        if (!mounted) return;
        activityAliveRef.current = false;
        // Activity is gone. Show resume button so the user can relaunch
        // in place, AND let the parent react if it cares (most don't).
        setShowResume(true);
        onNativeExitRef.current?.();
      });
      offError = await onNativeError((err) => {
        if (!mounted) return;
        // Note: native emitError() doesn't include sessionId today, so
        // we can't filter cross-mount the way we do for release events.
        // OK in practice: errors are always immediately followed by a
        // release event which IS filtered, and that release handles
        // the UI state (showResume). The error here just propagates
        // the classification to the parent's refresh logic.
        const kind: "manifest" | "media" | "network" =
          err.kind.includes("HTTP") || err.kind.includes("NETWORK")
            ? "network"
            : err.kind.includes("FORMAT") || err.kind.includes("DECODER")
              ? "media"
              : "manifest";
        onFatalErrorRef.current?.(kind);
      });
      if (!mounted) {
        offRelease?.();
        offError?.();
        return;
      }
      // Initial auto-launch.
      void launch();
    })();

    return () => {
      mounted = false;
      offRelease?.();
      offError?.();
      activityAliveRef.current = false;
      // ACTION_STOP broadcast → Activity finishes itself if still up.
      // No slot release POST — VOD streams are direct CDN URLs.
      void stopNativeIptv();
    };
    // launch is stable (useCallback with []), so this effect runs once
    // per mount. Source changes are picked up via the refs above.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [launch]);

  if (showResume) {
    return (
      <button
        type="button"
        onClick={launch}
        aria-label="Resume playback"
        className="group relative flex w-full items-center justify-center overflow-hidden rounded-lg bg-black text-white transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        style={{ aspectRatio: "16 / 9" }}
      >
        <div className="flex flex-col items-center gap-3">
          <span className="flex h-20 w-20 items-center justify-center rounded-full bg-white/15 ring-2 ring-white/40 transition group-hover:bg-white/25 group-focus-visible:scale-110 group-focus-visible:bg-accent group-focus-visible:ring-white">
            <PlayIcon className="h-10 w-10" aria-hidden />
          </span>
          <span className="text-sm font-medium uppercase tracking-wider text-white/85">
            Tap to resume
          </span>
          {title && (
            <span className="text-xs text-white/60">{title}</span>
          )}
        </div>
      </button>
    );
  }

  // 16:9 black placeholder while the Activity is up over the WebView —
  // keeps the React layout from shifting.
  return (
    <div
      className="w-full overflow-hidden rounded-lg bg-black"
      style={{ aspectRatio: "16 / 9" }}
      aria-label={title ?? "VOD player"}
    />
  );
}
