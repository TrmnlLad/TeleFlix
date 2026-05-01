// Native-shell helpers (Capacitor APK). On non-native (browser dev), the
// helpers are no-ops so call sites can use them unconditionally.
//
// Back-button handling: Capacitor's `App` plugin emits a 'backButton' event
// on Android only, which DISABLES the WebView's default back behavior. We
// must explicitly walk a LIFO handler stack and either close a modal/drawer
// or call `window.history.back()` / `App.exitApp()`. See `App.addListener`
// docs: https://capacitorjs.com/docs/apis/app

import { Capacitor } from "@capacitor/core";
import { App } from "@capacitor/app";

export function isNative(): boolean {
  return Capacitor.isNativePlatform();
}

export type BackHandler = () => boolean | Promise<boolean>;

const stack: BackHandler[] = [];
let listenerInstalled = false;

async function installListenerOnce(): Promise<void> {
  if (listenerInstalled || !isNative()) return;
  listenerInstalled = true;
  await App.addListener("backButton", async () => {
    // LIFO: most recently pushed handler claims the press first.
    for (let i = stack.length - 1; i >= 0; i--) {
      const handled = await stack[i]();
      if (handled) return;
    }
    // No handler claimed it. Either go back in router history, or exit.
    if (window.history.length > 1) {
      window.history.back();
    } else {
      void App.exitApp();
    }
  });
}

void installListenerOnce();

/** Push a back-button handler. Returns an unsubscribe fn — usable directly
 * as a `useEffect` cleanup. Handler returns true to claim the press. */
export function pushBackHandler(handler: BackHandler): () => void {
  stack.push(handler);
  return () => {
    const i = stack.lastIndexOf(handler);
    if (i >= 0) stack.splice(i, 1);
  };
}
