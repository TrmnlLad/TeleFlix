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
  stop(): Promise<void>;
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

export async function stopNativeIptv(): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  try {
    await native.stop();
  } catch {
    // Activity may already be finishing — ignore.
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
