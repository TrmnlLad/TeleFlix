// localStorage-backed IPTV recents (last-N played channels) for the home
// page FeaturedLiveRow and the /live "Continue Watching" row. Persisted
// via Zustand middleware — same pattern as recent-searches.ts.
//
// Bigplans4 STOP E: per-profile sharded. zustand v5 types `persist.name`
// as `string`, so we bootstrap with a sentinel ("unselected") and then
// re-key via `useIptvRecents.persist.setOptions({ name: ... })` followed
// by `rehydrate()` on profile selection. The `rehydrateForProfile`
// helper is the single entry point — `profile-store.ts::select` calls
// it after every selection change, and `hydrate` calls it once after
// the device's stored selectedId resolves.
//
// version bump: 3 (was 2). The migrate returns empty state — anonymous
// pre-Bigplans4 entries are dropped on first selection.

import { create } from "zustand";
import { persist } from "zustand/middleware";

export interface IptvRecentEntry {
  streamId: number;
  name: string;
  streamIcon: string | null;
  categoryId: string | null;
  lastPlayedAt: number;
}

interface IptvRecentsState {
  recent: IptvRecentEntry[];
  push: (entry: Omit<IptvRecentEntry, "lastPlayedAt">) => void;
  clear: () => void;
}

const MAX_RECENT = 12;

export const useIptvRecents = create<IptvRecentsState>()(
  persist(
    (set) => ({
      recent: [],
      push: (entry) =>
        set((state) => {
          const filtered = state.recent.filter((r) => r.streamId !== entry.streamId);
          const next = [{ ...entry, lastPlayedAt: Date.now() }, ...filtered].slice(0, MAX_RECENT);
          return { recent: next };
        }),
      clear: () => set({ recent: [] }),
    }),
    {
      // Bootstrap key. The store is re-keyed via `setOptions` from the
      // profile-store as soon as a profile id is known.
      name: "teleflix:iptv-recents:unselected",
      version: 3,
      migrate: () => ({ recent: [] }),
    },
  ),
);

export function rehydrateIptvRecentsForProfile(profileId: string | null): void {
  useIptvRecents.persist.setOptions({
    name: `teleflix:iptv-recents:${profileId ?? "unselected"}`,
  });
  void useIptvRecents.persist.rehydrate();
}
