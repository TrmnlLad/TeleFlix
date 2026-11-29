// Bridge to the custom Android IptvPlayer Capacitor plugin
// (android/app/src/main/java/us/chato/teleflix/IptvPlayerPlugin.kt).
//
// Plugin contract:
//   start({ src, sessionId, title })  — opens the native ExoPlayer Activity
//   stop()                            — broadcasts an intent that finishes the
//                                       Activity (dispatchable from JS so
//                                       React unmount can dismiss the player)
//   addListener("release", cb)        — fires from Activity.onDestroy on
//                                       every teardown path
//   addListener("error", cb)          — fires on PlaybackException

import {
  Capacitor,
  registerPlugin,
  type PluginListenerHandle,
} from "@capacitor/core";

interface IptvPlayerPluginShape {
  start(opts: {
    src: string;
    sessionId: string;
    title: string;
    mode?: "live" | "vod";
  }): Promise<void>;
  stop(opts?: { sessionId?: string }): Promise<void>;
  /** In-place source switch — sends ACTION_SWITCH_SOURCE broadcast to a
   * running Activity. Activity calls player.stop() + setMediaItem(new)
   * + prepare() without finishing itself, so the codec stays held and
   * there's no teardown/recreate race.
   *
   * Two distinct sessionId fields:
   *   sessionId       — the sessionId the Activity should ADOPT after
   *                     the switch. For VOD provider-chip switches this
   *                     is unchanged from before; for IPTV channel
   *                     switches it's the freshly-minted session from
   *                     slot.acquire.
   *   targetSessionId — the sessionId the Activity is CURRENTLY bound
   *                     to (used as the broadcast filter so a stale
   *                     switch from a tearing-down effect can't land
   *                     on a sibling Activity). Defaults to sessionId
   *                     for backward compat with callers that don't
   *                     pass it. */
  switchSource(opts: {
    src: string;
    sessionId: string;
    targetSessionId?: string;
    title?: string;
  }): Promise<void>;
  /** In-place refresh — sends ACTION_REFRESH to the running Activity,
   * which calls player.stop() + setMediaItem(currentSrc) + prepare()
   * to force a re-fetch of the m3u8 through our proxy. Use this from
   * the JS recovery path (LivePage's playerEpoch bump) so a fatal
   * error triggers ExoPlayer to retry the same channel WITHOUT
   * destroying the Activity / Surface — critical on Pi 4 / rpi4_tv
   * builds whose Mesa graphics allocator SIGABRTs on rapid Surface
   * destroy+recreate. */
  refresh(opts: { sessionId: string }): Promise<void>;
  addListener(
    eventName: "release",
    listener: (event: { sessionId: string; reason: string }) => void,
  ): Promise<PluginListenerHandle>;
  addListener(
    eventName: "error",
    listener: (event: { kind: string; message: string }) => void,
  ): Promise<PluginListenerHandle>;
}

const native = registerPlugin<IptvPlayerPluginShape>("IptvPlayer");

export interface NativeIptvOptions {
  /** m3u8 URL — should already be absolute (apiUrl()-resolved) since the
   * native player runs outside the WebView's relative-URL resolution. */
  src: string;
  sessionId: string;
  title: string;
  /** Playback profile. Defaults to "live" so existing IPTV callers work
   * without changes. "vod" switches the Activity to PlayerView with a
   * D-pad-navigable controller bar (seek/play/pause/fullscreen) and
   * disables the live-only stall-recovery watchdog. */
  mode?: "live" | "vod";
}

export async function startNativeIptv(opts: NativeIptvOptions): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  await native.start(opts);
}

export async function stopNativeIptv(sessionId?: string): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  try {
    // Targeting by sessionId is critical — without it, a stop broadcast
    // queued by a tearing-down React effect can race onto a freshly-
    // launched Activity (different sid) and kill it. See the per-Activity
    // filter in IptvPlayerActivity.stopReceiver.
    await native.stop({ sessionId: sessionId ?? "" });
  } catch {
    // Activity may already be finishing — ignore.
  }
}

export async function switchNativeIptvSource(opts: {
  src: string;
  sessionId: string;
  /** Defaults to `sessionId` if omitted (covers the VOD provider-chip
   * case where the session doesn't change). Pass the OLD sessionId
   * when the Activity is about to be re-bound to a fresh session
   * (IPTV channel switch path). */
  targetSessionId?: string;
  title?: string;
}): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  try {
    await native.switchSource({
      src: opts.src,
      sessionId: opts.sessionId,
      targetSessionId: opts.targetSessionId ?? opts.sessionId,
      title: opts.title ?? "",
    });
  } catch {
    // Activity may have died between when the caller saw it alive and
    // when the broadcast was dispatched. The caller's release listener
    // will fire the resume-button affordance — nothing to do here.
  }
}

/** Force a re-fetch of the current m3u8 on a running Activity.
 * No-op (and silent) if no Activity matches the sessionId — caller's
 * release listener handles the relaunch affordance in that case. */
export async function refreshNativeIptv(sessionId: string): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  if (!sessionId) return;
  try {
    await native.refresh({ sessionId });
  } catch {
    // Activity may have died — see comment on switchNativeIptvSource.
  }
}

export async function onNativeRelease(
  cb: (event: { sessionId: string; reason: string }) => void,
): Promise<() => void> {
  if (!Capacitor.isNativePlatform()) return () => {};
  const handle = await native.addListener("release", cb);
  return () => void handle.remove();
}

export async function onNativeError(
  cb: (event: { kind: string; message: string }) => void,
): Promise<() => void> {
  if (!Capacitor.isNativePlatform()) return () => {};
  const handle = await native.addListener("error", cb);
  return () => void handle.remove();
}
