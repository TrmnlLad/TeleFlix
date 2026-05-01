// Persistent per-device "selected profile id" storage.
//
// PROFILE PERSISTENCE MODEL
//
// Earlier iterations tried a "session only" pattern (sessionStorage
// on web, in-memory variable on native) to mimic Netflix's
// "Who's watching?" picker on every cold-start. That broke in a
// real-world failure mode: on Android, the Capacitor WebView's
// renderer process can be evicted by Android's lowmemory killer
// while a fullscreen ExoPlayer Activity (live IPTV or ad-free VOD)
// holds the foreground and consumes RAM. When the user backs out of
// the player, the WebView restarts with a fresh JS context — every
// in-memory variable is gone, sessionStorage doesn't help (no
// equivalent on native), and the gate runs hydrate() against an
// empty selection → picker shows again. From the user's POV, normal
// "watch a movie, press back" navigation forces a re-pick. Bad UX.
//
// We persist on both surfaces:
//
//   * Native (Capacitor APK): @capacitor/preferences, which writes
//     to Android SharedPreferences. Survives WebView process death,
//     activity transitions, and OS-level cache clears short of
//     "Clear App Data" or app uninstall.
//   * Web: localStorage. Survives reloads, tab close+reopen, and
//     browser restart. Cleared by the user via Site Settings →
//     Cookies and Site Data, or via our own ProfileSwitcher.
//
// To switch profiles the user uses the navbar avatar's popover
// (ProfileSwitcher) — that's a one-tap explicit interaction, not a
// surprise picker. First-ever launch with no profile set still
// shows the FirstRunWizard via the gate's "profiles.length === 0"
// branch.
//
// `migrateLegacyProfileKey` cleans up keys from the previous in-
// memory iteration so they don't pollute future cold-starts. The
// legacy key list is the union of every key shape this module has
// ever used.

import { Capacitor } from "@capacitor/core";
import { Preferences } from "@capacitor/preferences";

const KEY = "teleflix:device-selected-profile";

// Old key shapes from previous device-storage iterations. Cleaned up
// at hydrate; carrying state under any of these would be a no-op.
const LEGACY_KEYS = [
  "teleflix:session-selected-profile", // session-only iteration
  "teleflix:profile", // Bigplans2 stub
];

export const deviceStorage = {
  async getSelectedProfile(): Promise<string | null> {
    if (Capacitor.isNativePlatform()) {
      try {
        const { value } = await Preferences.get({ key: KEY });
        return value ?? null;
      } catch {
        return null;
      }
    }
    try {
      return localStorage.getItem(KEY);
    } catch {
      return null;
    }
  },

  async setSelectedProfile(id: string): Promise<void> {
    if (Capacitor.isNativePlatform()) {
      try {
        await Preferences.set({ key: KEY, value: id });
      } catch {
        /* preferences plugin missing — selection is in-memory only */
      }
      return;
    }
    try {
      localStorage.setItem(KEY, id);
    } catch {
      /* storage disabled — selection lives in zustand for this load */
    }
  },

  async clearSelectedProfile(): Promise<void> {
    if (Capacitor.isNativePlatform()) {
      try {
        await Preferences.remove({ key: KEY });
      } catch {
        /* noop */
      }
      return;
    }
    try {
      localStorage.removeItem(KEY);
    } catch {
      /* fall through */
    }
  },

  /** Sweep stale persistent keys from earlier device-storage shapes.
   * Idempotent. Safe to call on every hydrate. */
  async migrateLegacyProfileKey(): Promise<void> {
    if (typeof localStorage !== "undefined") {
      for (const k of LEGACY_KEYS) {
        try {
          localStorage.removeItem(k);
        } catch {
          /* noop */
        }
      }
    }
    if (Capacitor.isNativePlatform()) {
      try {
        for (const k of LEGACY_KEYS) {
          await Preferences.remove({ key: k });
        }
      } catch {
        /* plugin missing or disabled — selection is ephemeral anyway */
      }
    }
  },
};
