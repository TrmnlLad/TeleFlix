// Recent searches store. Bigplans4 STOP E: per-profile sharded — same
// pattern as `iptv-recents.ts`. See that file for the rekey rationale.

import { create } from "zustand";
import { persist } from "zustand/middleware";

interface RecentSearchesState {
  recent: string[];
  push: (query: string) => void;
  clear: () => void;
}

const MAX_RECENT = 10;

export const useRecentSearches = create<RecentSearchesState>()(
  persist(
    (set) => ({
      recent: [],
      push: (query) =>
        set((state) => {
          const trimmed = query.trim();
          if (!trimmed) return state;
          const filtered = state.recent.filter((q) => q.toLowerCase() !== trimmed.toLowerCase());
          return { recent: [trimmed, ...filtered].slice(0, MAX_RECENT) };
        }),
      clear: () => set({ recent: [] }),
    }),
    {
      name: "teleflix:recent-searches:unselected",
      version: 2,
      migrate: () => ({ recent: [] }),
    },
  ),
);

export function rehydrateRecentSearchesForProfile(profileId: string | null): void {
  useRecentSearches.persist.setOptions({
    name: `teleflix:recent-searches:${profileId ?? "unselected"}`,
  });
  void useRecentSearches.persist.rehydrate();
}
