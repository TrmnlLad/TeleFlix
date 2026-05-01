// Profile state store (Bigplans4 §5.2). Replaces the Bigplans2 stub
// at `lib/profile.ts`. State machine:
//
//   idle → loading → (error | ready)
//
// Hydration: parallel fetch of the device-stored selectedId AND the
// backend's /profiles list. Once both resolve, we sync the selection
// against the live catalog (drop selection if the profile was deleted
// from another device per §6.4).
//
// Not using zustand's `persist` middleware: persistence is async (only
// on native) and only stores ONE field. The full state lives on the
// backend. Hydration is two parallel fetches expressed imperatively;
// errors during hydration matter and need their own UI state.

import { create } from "zustand";
import { apiClient, unwrapOrThrow } from "@/api/teleflix/client";
import type { components } from "@/api/teleflix/schema";
import { deviceStorage } from "@/lib/device-storage";

export type ProfileResponse = components["schemas"]["ProfileResponse"];
export type PublicAccount = components["schemas"]["PublicAccount"];

export type ProfileStoreStatus = "idle" | "loading" | "ready" | "error";

export interface ProfileState {
  status: ProfileStoreStatus;
  profiles: ProfileResponse[];
  selectedId: string | null;
  error: string | null;

  hydrate: () => Promise<void>;
  refresh: () => Promise<void>;
  select: (id: string) => Promise<void>;
  clearSelection: () => Promise<void>;
}

export const useProfileStore = create<ProfileState>((set, get) => ({
  status: "idle",
  profiles: [],
  selectedId: null,
  error: null,

  async hydrate() {
    if (get().status === "loading") return; // dedupe parallel mounts
    set({ status: "loading", error: null });
    try {
      // Migrate the Bigplans2 stub key before reading the new key.
      await deviceStorage.migrateLegacyProfileKey();

      const [storedId, listResp] = await Promise.all([
        deviceStorage.getSelectedProfile(),
        apiClient.GET("/profiles", {}),
      ]);
      const profiles = await unwrapOrThrow(listResp);
      const selectedId =
        storedId && profiles.some((p) => p.id === storedId) ? storedId : null;
      // Stale device selection (deleted from another device per §6.4).
      if (storedId && !selectedId) {
        await deviceStorage.clearSelectedProfile();
      }
      set({ status: "ready", profiles, selectedId, error: null });
      // Re-key the per-profile zustand stores once we know the selection.
      // Dynamic imports avoid the circular dep with this store.
      if (selectedId) {
        const [{ rehydrateIptvRecentsForProfile }, { rehydrateRecentSearchesForProfile }] =
          await Promise.all([
            import("@/stores/iptv-recents"),
            import("@/stores/recent-searches"),
          ]);
        rehydrateIptvRecentsForProfile(selectedId);
        rehydrateRecentSearchesForProfile(selectedId);
      }
    } catch (e) {
      set({ status: "error", error: String(e) });
    }
  },

  async refresh() {
    const previousIds = new Set(get().profiles.map((p) => p.id));
    const resp = await apiClient.GET("/profiles", {});
    const profiles = await unwrapOrThrow(resp);
    const nextIds = new Set(profiles.map((p) => p.id));
    // Sweep per-profile localStorage keys for any profile that just
    // disappeared from the catalog (deleted on this device or another).
    // Without this, `teleflix:iptv-recents:<deleted_id>` and
    // `teleflix:recent-searches:<deleted_id>` accumulate forever.
    if (typeof localStorage !== "undefined") {
      for (const id of previousIds) {
        if (nextIds.has(id)) continue;
        try {
          localStorage.removeItem(`teleflix:iptv-recents:${id}`);
          localStorage.removeItem(`teleflix:recent-searches:${id}`);
        } catch {
          /* storage disabled — best-effort */
        }
      }
    }
    set({ profiles });
  },

  async select(id: string) {
    await deviceStorage.setSelectedProfile(id);
    void apiClient.POST("/profiles/{profile_id}/touch", {
      params: { path: { profile_id: id } },
    });
    set({ selectedId: id });
    // Re-key per-profile zustand stores via setOptions + rehydrate.
    // Dynamic imports avoid circular deps. See the helpers' docstrings
    // for the rationale (zustand v5 types persist.name as string).
    const [{ rehydrateIptvRecentsForProfile }, { rehydrateRecentSearchesForProfile }] =
      await Promise.all([
        import("@/stores/iptv-recents"),
        import("@/stores/recent-searches"),
      ]);
    rehydrateIptvRecentsForProfile(id);
    rehydrateRecentSearchesForProfile(id);
  },

  async clearSelection() {
    await deviceStorage.clearSelectedProfile();
    set({ selectedId: null });
  },
}));
