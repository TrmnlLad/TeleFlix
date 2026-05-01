// Bridge to the native RemoteCursor Capacitor plugin
// (android/app/src/main/java/us/chato/teleflix/RemoteCursorPlugin.kt).
//
// Sole responsibility: dispatch a synthetic touch on the WebView at given
// CSS-pixel coordinates so cross-origin iframe contents (VidFast.pro
// player) can receive the click.

import { Capacitor, registerPlugin } from "@capacitor/core";

interface RemoteCursorShape {
  tapAt(opts: { x: number; y: number }): Promise<void>;
}

const native = registerPlugin<RemoteCursorShape>("RemoteCursor");

export async function nativeTapAt(x: number, y: number): Promise<void> {
  if (!Capacitor.isNativePlatform()) return;
  try {
    await native.tapAt({ x, y });
  } catch {
    // Swallow — the JS-level click dispatched in parallel in cursor-mode.ts
    // covers parent-page elements; only the iframe-internal path depends on
    // this native call, and there's nothing useful to do on failure.
  }
}
