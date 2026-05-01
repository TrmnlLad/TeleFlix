// /live and /live/watch/:streamId — single rail-driven IPTV page.
//
// The acquire-stream useQuery is preserved byte-for-byte from the deleted
// live-watch-page.tsx (queryKey ["iptv","acquire",streamId], retry:false,
// staleTime:0, gcTime:0). Slot release on unmount lives inside <IptvPlayer>.

import { useCallback, useEffect, type ReactNode } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { ApiError } from "@/api/teleflix/errors";
import type { LiveChannel } from "@/api/iptv/hooks";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { ChannelRail } from "@/features/iptv/channel-rail";
import { NowPlayingStrip } from "@/features/iptv/now-playing-strip";
import { SlotBusyBanner } from "@/features/iptv/slot-busy-banner";
import { UpNextRow } from "@/features/iptv/up-next-row";
import { IptvPlayer } from "@/features/player/iptv-player";
import { apiUrl } from "@/lib/api-base";
import { markOffline } from "@/lib/channel-status-cache";
import { apiFetch } from "@/lib/api-fetch";
import { stripCategoryPrefix } from "@/lib/category-prefix";
import { useIptvRecents } from "@/stores/iptv-recents";
import { useProfileStore } from "@/stores/profile-store";

interface AcquireResult {
  sessionId: string;
  src: string;
}

async function acquireStream(
  streamId: number,
  signal?: AbortSignal,
): Promise<AcquireResult> {
  // hls.js refreshes the live m3u8 on its own internal HTTP loader every
  // ~targetduration seconds (~6s for typical IPTV). That loader does NOT
  // carry our X-Teleflix-Profile header, so the backend's require_profile
  // dep would fall back to "default" on every refresh — which silently
  // preempted the OTHER tab's session whenever it shared the same profile
  // pinning. Encode the profile in the URL itself so every refresh
  // round-trip carries it. Backend reads from header OR ?profile= query.
  const profileId = useProfileStore.getState().selectedId ?? "default";
  const src =
    apiUrl(`/iptv/stream/live/${streamId}.m3u8`) +
    `?profile=${encodeURIComponent(profileId)}`;
  const r = await apiFetch(src, { signal });
  if (!r.ok) {
    const data = (await r.json().catch(() => null)) as
      | { error?: { code?: string; message?: string; details?: Record<string, unknown> } }
      | null;
    throw ApiError.fromResponse(r, data ?? undefined);
  }
  return { sessionId: r.headers.get("x-iptv-session") ?? "", src };
}

export function LivePage(): ReactNode {
  const params = useParams<{ streamId?: string }>();
  const streamId = params.streamId ? Number(params.streamId) : null;
  const navigate = useNavigate();
  const location = useLocation();
  const pushRecent = useIptvRecents((s) => s.push);
  const channelFromState =
    (location.state as { channel?: LiveChannel } | null)?.channel ?? null;

  const acquire = useQuery<AcquireResult, ApiError>({
    queryKey: ["iptv", "acquire", streamId],
    queryFn: ({ signal }) => acquireStream(streamId!, signal),
    enabled: !!streamId && Number.isFinite(streamId),
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });

  useEffect(() => {
    if (!acquire.data || !channelFromState || !streamId) return;
    pushRecent({
      streamId,
      name: channelFromState.name,
      streamIcon: channelFromState.stream_icon ?? null,
      categoryId: channelFromState.category_id ?? null,
    });
  }, [acquire.data, channelFromState, streamId, pushRecent]);

  // Remember offline-placeholder failures so the rail can surface them as red
  // before the user re-clicks. 5-min TTL via channel-status-cache.
  useEffect(() => {
    if (!acquire.error || !streamId) return;
    if (acquire.error.code === "IPTV_CHANNEL_MISSING") {
      const reason = acquire.error.body?.details?.reason;
      if (reason === "offline_placeholder") markOffline(streamId);
    }
  }, [acquire.error, streamId]);

  const onSelect = useCallback(
    (channel: LiveChannel) => {
      navigate(`/live/watch/${channel.stream_id}`, { state: { channel } });
    },
    [navigate],
  );

  const onFatalError = useCallback(
    (kind: "manifest" | "media" | "network") => {
      if (kind === "manifest" || kind === "network") void acquire.refetch();
    },
    [acquire],
  );

  return (
    // Split-pane (rail-left + player-right) from `md` (768px) up — the
    // user prefers this layout on iPhone landscape (~932px) over a
    // stacked column. Below `md` (iPhone portrait), the page stacks
    // vertically and the rail caps its own scrollable height so the
    // player below stays reachable with a short scroll.
    //
    // `min-w-0` on both the flex container AND the flex-1 child is
    // load-bearing: in flex-row, `flex-1` defaults to `min-width: auto`
    // (= content's intrinsic width), so a long channel title or a wide
    // UpNextRow card can push <main> past its allocated cell, which
    // then expands the parent flex past the viewport. On iPhone Safari
    // that surfaces as a horizontal scroll affordance, which in turn
    // breaks the sticky <header> position after pinch-zoom (header's
    // `left` doesn't track the user's horizontal scroll position →
    // pinned off-axis → looks broken until the next React render).
    // `min-w-0` lets <main> shrink to its allocated width and any
    // overflow lives inside its own scroll context (e.g. .row-scroller).
    <div className="flex min-w-0 flex-col md:flex-row">
      <ChannelRail selectedStreamId={streamId} onSelect={onSelect} />
      <main className="min-w-0 flex-1">
        {!streamId ? (
          // Empty state shows alongside the rail on the split-pane
          // layouts; on mobile portrait (stacked) the rail itself
          // serves as the prompt so we hide the redundant card.
          <EmptyMainDesktopOnly />
        ) : acquire.isError &&
          (acquire.error.code === "IPTV_SLOT_BUSY" ||
            acquire.error.code === "IPTV_SLOT_BUSY_UPSTREAM") ? (
          <div className="py-6 safe-px-6">
            <SlotBusyBanner
              error={acquire.error}
              onRetry={() => void acquire.refetch()}
            />
          </div>
        ) : acquire.isError ? (
          <div className="py-6 safe-px-6">
            <ErrorState
              error={acquire.error}
              onRetry={() => void acquire.refetch()}
            />
          </div>
        ) : acquire.isLoading || !acquire.data ? (
          <div className="grid h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] place-items-center">
            <div className="text-center">
              <LoadingSpinner />
              <div className="mt-3 text-xs text-text-4">Acquiring stream slot…</div>
            </div>
          </div>
        ) : (
          // Center + cap the player so it doesn't dominate a 1280×720 TV
          // screen (rail + 1000px main = 562px-tall video at full main width,
          // pushing the now-playing strip mostly off-screen). 4xl (896px)
          // gives a 504px-tall player that leaves comfortable room for chrome
          // on TV viewports while still being plenty large on phones.
          <div className="mx-auto w-full max-w-4xl space-y-4 pt-3 pb-12 safe-px-3 md:safe-px-4 md:pt-4">
            <IptvPlayer
              src={acquire.data.src}
              sessionId={acquire.data.sessionId}
              // Strip the "MXC|" / "LAT|" / etc. category prefix from
              // the on-player title — those tags are useful in the rail
              // for filtering but on the player they look like garbage.
              title={
                channelFromState
                  ? stripCategoryPrefix(channelFromState.name)
                  : `Channel ${streamId}`
              }
              onFatalError={onFatalError}
              // Native-only: dropping :streamId from the URL causes
              // <LivePage> to re-render with streamId=null, unmounting
              // <IptvPlayer> and finishing the cleanup chain.
              onNativeExit={() => navigate("/live")}
            />
            <NowPlayingStrip streamId={streamId} channel={channelFromState} />
            <UpNextRow streamId={streamId} />
          </div>
        )}
      </main>
    </div>
  );
}

function EmptyMainDesktopOnly(): ReactNode {
  return (
    <div className="hidden h-[calc(100vh-3.5rem)] h-[calc(100dvh-3.5rem)] place-items-center px-6 md:grid">
      <div className="text-center text-text-3">
        <div className="text-lg font-semibold text-text-1">Pick a channel</div>
        <div className="mt-2 text-sm">Use the rail on the left to start watching.</div>
      </div>
    </div>
  );
}
