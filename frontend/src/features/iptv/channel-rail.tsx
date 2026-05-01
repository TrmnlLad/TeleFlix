import { useEffect, useMemo, useState, type ReactNode } from "react";
import { MagnifyingGlassIcon, XMarkIcon } from "@heroicons/react/24/outline";

import {
  useChannelStatuses,
  useLiveCategories,
  useLiveStreams,
  type ChannelProbeStatus,
  type LiveChannel,
} from "@/api/iptv/hooks";
import { VirtualKeyboard } from "@/components/virtual-keyboard";
import { parseCategoryPrefix, stripCategoryPrefix } from "@/lib/category-prefix";
import { cn } from "@/lib/cn";

import { ChannelRailRow } from "./channel-rail-row";

type Region = "ALL" | "LATAM" | "EU" | "EN" | "OTHER";

const REGIONS: Region[] = ["ALL", "LATAM", "EU", "EN", "OTHER"];
const DEFAULT_CATEGORY_ID = "151";

interface ChannelRailProps {
  selectedStreamId: number | null;
  onSelect: (channel: LiveChannel) => void;
}

export function ChannelRail({
  selectedStreamId,
  onSelect,
}: ChannelRailProps): ReactNode {
  const [region, setRegion] = useState<Region>("LATAM");
  const [search, setSearch] = useState("");
  const [selectedCat, setSelectedCat] = useState<string>(DEFAULT_CATEGORY_ID);
  const [keyboardOpen, setKeyboardOpen] = useState(false);

  const cats = useLiveCategories();
  const filteredCats = useMemo(() => {
    const all = cats.data ?? [];
    return all.filter((c) => {
      if (region === "ALL") return true;
      const p = parseCategoryPrefix(c.category_name);
      if (!p) return region === "OTHER";
      return p.region === region;
    });
  }, [cats.data, region]);

  // If region or category data shifts and selectedCat is no longer in the
  // visible list, snap to the first one. Stops "I changed region but the
  // rail still shows old channels" confusion.
  useEffect(() => {
    if (filteredCats.length === 0) return;
    if (filteredCats.some((c) => c.category_id === selectedCat)) return;
    setSelectedCat(filteredCats[0].category_id);
  }, [filteredCats, selectedCat]);

  const streams = useLiveStreams(selectedCat);
  const filteredChans = useMemo(() => {
    const all = streams.data ?? [];
    if (!search) return all;
    const term = search.toLowerCase();
    return all.filter((c) => c.name.toLowerCase().includes(term));
  }, [streams.data, search]);

  // Probe ALL channels in the selected category (not just the search-filtered
  // subset) so changing the search string doesn't refire probes. Backend
  // caches each id 30 min so re-probes are free.
  const allCatStreamIds = useMemo(
    () => (streams.data ?? []).map((c) => c.stream_id),
    [streams.data],
  );
  const statuses = useChannelStatuses(allCatStreamIds);
  const statusFor = (streamId: number): ChannelProbeStatus | "loading" => {
    if (statuses.isLoading || statuses.isFetching) return "loading";
    return statuses.data?.[String(streamId)]?.status ?? "unknown";
  };

  const activeCat = filteredCats.find((c) => c.category_id === selectedCat);
  const liveCount = statuses.data
    ? Object.values(statuses.data).filter((e) => e.status === "live").length
    : 0;
  const countLabel = streams.isLoading
    ? "Loading…"
    : statuses.isLoading || statuses.isFetching
      ? `${filteredChans.length} channel${filteredChans.length === 1 ? "" : "s"} · checking…`
      : `${liveCount}/${filteredChans.length} live`;

  return (
    <>
      <aside
        // Fixed full-viewport height so the rail fills the screen left side
        // edge-to-edge. The empty area inside (when filtered content is
        // short) is bg-bg-1 — visually identical to the rail itself, so it
        // reads as "rail, no more channels" not "ugly page-bg leaking".
        //
        // No overflow on the aside itself — overflow on the aside breaks
        // Android System WebView's spatial navigation in subtle ways
        // (focus gets trapped, D-pad arrow keys eaten as scroll events
        // before reaching focusable children). The inner list keeps its
        // own overflow scroll.
        // transform-gpu (translateZ(0)) forces a dedicated compositing
        // layer so the sticky sidebar tracks the visual viewport
        // correctly through iOS Safari pinch-zoom (without it, the
        // sidebar can detach from the layout-viewport top and look
        // broken until a scroll nudge fires — see lib/ios-viewport-fix
        // for the global recovery hook that pairs with this).
        className="flex w-full shrink-0 transform-gpu flex-col border-b border-bg-3 bg-bg-1 md:sticky md:top-14 md:h-[calc(100vh-3.5rem)] md:h-[calc(100dvh-3.5rem)] md:w-[280px] md:border-b-0 md:border-r lg:w-[300px]"
      >
        <div className="space-y-2 border-b border-bg-3 py-3 safe-px-3">
          <div className="flex flex-wrap gap-1">
            {REGIONS.map((r) => (
              <button
                key={r}
                type="button"
                onClick={() => setRegion(r)}
                className={cn(
                  "rounded px-2 py-1 text-xs font-medium transition",
                  region === r
                    ? "bg-accent text-white"
                    : "bg-bg-2 text-text-3 hover:text-text-1",
                )}
              >
                {r}
              </button>
            ))}
          </div>
          <select
            value={selectedCat}
            onChange={(e) => setSelectedCat(e.target.value)}
            className="w-full rounded border border-bg-3 bg-bg-2 px-2 py-1.5 text-xs text-text-2 focus:border-accent focus:outline-none"
          >
            {filteredCats.map((c) => (
              <option key={c.category_id} value={c.category_id}>
                {c.category_name}
              </option>
            ))}
          </select>
          <SearchTrigger
            value={search}
            onOpen={() => setKeyboardOpen(true)}
            onClear={() => setSearch("")}
          />
          <div className="px-0.5 text-[11px] uppercase tracking-wider text-text-4">
            {countLabel}
            {activeCat && (
              <span className="ml-1.5 text-text-3">
                · {stripCategoryPrefix(activeCat.category_name)}
              </span>
            )}
          </div>
        </div>
        {/* Internal scroll container for the channel list. min-h-0 is
            required for flex-1 + overflow-y-auto to actually clip overflow
            (without it, flex's default min-height: auto = content-height
            forces the parent to grow to content size, defeating the
            overflow). md:max-h-none cancels the mobile cap so the rail
            sidebar fills the viewport on iPhone landscape, iPad, desktop,
            and TV. The portrait-mobile cap is 50vh so the player below
            the stacked rail stays a short scroll away. */}
        <div className="max-h-[50vh] min-h-0 flex-1 overflow-y-auto overscroll-contain md:max-h-none">
          {streams.isLoading ? (
            <div className="py-4 text-xs text-text-4 safe-px-3">Loading channels…</div>
          ) : filteredChans.length === 0 ? (
            <div className="py-4 text-xs text-text-4 safe-px-3">No channels match.</div>
          ) : (
            filteredChans.map((c) => (
              <ChannelRailRow
                key={c.stream_id}
                channel={c}
                active={c.stream_id === selectedStreamId}
                proberStatus={statusFor(c.stream_id)}
                onSelect={onSelect}
              />
            ))
          )}
        </div>
      </aside>
      {keyboardOpen && (
        <VirtualKeyboard
          value={search}
          onChange={setSearch}
          onSubmit={() => setKeyboardOpen(false)}
          onClose={() => setKeyboardOpen(false)}
          previewLabel="Search channels…"
        />
      )}
    </>
  );
}

// SearchTrigger renders the search "input" as a real <button>, not a text
// input. Two reasons:
//   1) D-pad escape: focused readOnly <input> intercepts arrow keys as
//      cursor-move (even with no cursor), so D-pad-down on the rail's search
//      could get stuck. A <button> never does that — D-pad-down jumps to the
//      next focusable below cleanly.
//   2) Visual parity with how the keyboard works: the trigger is a
//      "click-to-open" surface, not a free-form text input, so styling it
//      as a button matches the actual interaction.
function SearchTrigger({
  value,
  onOpen,
  onClear,
}: {
  value: string;
  onOpen: () => void;
  onClear: () => void;
}): ReactNode {
  return (
    <div className="relative flex w-full items-stretch">
      <button
        type="button"
        onClick={onOpen}
        className="flex w-full items-center gap-2 rounded border border-bg-3 bg-bg-2 px-2 py-1.5 text-left text-xs text-text-2 transition hover:border-accent hover:text-text-1 focus-visible:border-accent"
      >
        <MagnifyingGlassIcon
          className="h-3.5 w-3.5 shrink-0 text-text-4"
          aria-hidden
        />
        <span className={cn("truncate", value ? "text-text-1" : "text-text-4")}>
          {value || "Search channels…"}
        </span>
      </button>
      {value.length > 0 && (
        <button
          type="button"
          onClick={onClear}
          aria-label="Clear search"
          title="Clear"
          className="ml-1 inline-flex h-7 w-7 shrink-0 items-center justify-center rounded border border-bg-3 bg-bg-2 text-text-3 transition hover:border-accent hover:text-text-1"
        >
          <XMarkIcon className="h-3.5 w-3.5" aria-hidden />
        </button>
      )}
    </div>
  );
}
