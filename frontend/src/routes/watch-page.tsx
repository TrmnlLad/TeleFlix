import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { XMarkIcon } from "@heroicons/react/24/outline";
import {
  getMovie,
  getTv,
  backdropUrl,
  type TmdbMovieDetail,
  type TmdbTvDetail,
} from "@/api/tmdb";
import { useResolveTitle, type ResolveResponse } from "@/api/teleflix/hooks";
import { LoadingSpinner } from "@/components/loading-spinner";
import { ErrorState } from "@/components/error-state";
import { VirtualCursor } from "@/components/virtual-cursor";
import { PlayerFrame } from "@/features/player/player-frame";
import { AdFreeStream, readAdFreePref, useAdFreeGpu, writeAdFreePref } from "@/features/player/ad-free-player";
import { NativeVodPlayer } from "@/features/player/native-vod-player";
import { isNative } from "@/lib/native";
import { isIframeEmbedBlocked } from "@/lib/embed-origin";

interface Props {
  type: "movie" | "series";
}

export function WatchPage({ type }: Props) {
  const params = useParams<{ tmdbId: string; season?: string; episode?: string }>();
  const tmdbId = Number(params.tmdbId);
  const season = type === "series" ? Number(params.season) : null;
  const episode = type === "series" ? Number(params.episode) : null;

  if (!Number.isFinite(tmdbId)) {
    return <ErrorState error={new Error("Invalid title id")} />;
  }
  if (type === "series" && (!Number.isFinite(season) || !Number.isFinite(episode))) {
    return <ErrorState error={new Error("Invalid season/episode")} />;
  }

  const backHref = type === "movie" ? `/title/movie/${tmdbId}` : `/title/tv/${tmdbId}`;

  // VirtualCursor only renders on native (TV remote). Mounted at the page
  // root so it overlays the player + chrome, and unmounts on navigation
  // away from /watch — keeps cursor mode strictly scoped to movie/series
  // playback as the user requested. Live IPTV uses native ExoPlayer in a
  // separate Activity and doesn't need this.
  //
  // onBack: explicit React Router nav to the title detail page. CRITICAL
  // that this is React-Router-driven (not window.history.back), because
  // VidFast iframe ads push entries onto the composite browser history
  // and a fall-through `history.back()` from the default backButton
  // handler would back-navigate the AD instead of leaving this page.
  const navigate = useNavigate();
  const onBack = useCallback(() => navigate(backHref), [navigate, backHref]);
  return (
    <>
      <ResolveAndPlay
        tmdbId={tmdbId}
        type={type}
        season={season}
        episode={episode}
        backHref={backHref}
      />
      <VirtualCursor onBack={onBack} />
    </>
  );
}

interface ResolveAndPlayProps {
  tmdbId: number;
  type: "movie" | "series";
  season: number | null;
  episode: number | null;
  backHref: string;
}

function ResolveAndPlay({ tmdbId, type, season, episode, backHref }: ResolveAndPlayProps) {
  // Default UX: iframe (fast, reliable, ads). User opts into ad-free explicitly,
  // accepting the ~30-75s extraction wait. Exception: when the page is served
  // from a raw LAN IP, VidFast's iframe refuses to play (555), so start in
  // ad-free mode. See lib/embed-origin.ts.
  const [adFree, setAdFree] = useState(() => isIframeEmbedBlocked() || readAdFreePref());
  const [bypassCache, setBypassCache] = useState(false);
  const resolve = useResolveTitle();
  const mutate = resolve.mutate;
  const reset = resolve.reset;

  const meta = useQuery<TmdbMovieDetail | TmdbTvDetail>({
    queryKey: ["tmdb", type, tmdbId, "for-poster"],
    queryFn: async ({ signal }) =>
      type === "movie" ? await getMovie(tmdbId, signal) : await getTv(tmdbId, signal),
    staleTime: 5 * 60_000,
  });

  const posterUrl = backdropUrl(meta.data?.backdrop_path, "w1280");

  // Effect deps are stable primitives, so StrictMode's double-fire only sends one
  // backend request and the result reliably populates resolve.data.
  useEffect(() => {
    mutate({
      tmdb_id: tmdbId,
      type,
      season: season ?? null,
      episode: episode ?? null,
      extract_stream: adFree,
      bypass_cache: bypassCache,
    });
  }, [mutate, tmdbId, type, season, episode, adFree, bypassCache]);

  const enableAdFree = () => {
    reset();
    setBypassCache(false);
    writeAdFreePref(true);
    setAdFree(true);
  };

  const disableAdFree = () => {
    reset();
    setBypassCache(false);
    writeAdFreePref(false);
    setAdFree(false);
  };

  const refreshSource = () => {
    reset();
    setBypassCache(true);
  };

  if (resolve.isError) {
    return (
      <div className="py-8">
        <ErrorState error={resolve.error} onRetry={refreshSource} />
        <div className="mt-4 text-center">
          <Link to={backHref} className="text-sm text-text-3 underline hover:text-text-1">
            ← Back to title
          </Link>
        </div>
      </div>
    );
  }

  if (!resolve.data) {
    return (
      <div className="py-12">
        <LoadingSpinner />
        <div className="mt-4 text-center text-sm text-text-4">
          {adFree
            ? bypassCache
              ? "Re-extracting ad-free streams…"
              : "Extracting ad-free streams — this takes ~30-75s on a cache miss."
            : "Loading player…"}
        </div>
      </div>
    );
  }

  return (
    <Player
      response={resolve.data}
      posterUrl={posterUrl}
      adFreeRequested={adFree}
      onEnableAdFree={enableAdFree}
      onDisableAdFree={disableAdFree}
      onRefreshSource={refreshSource}
      isRefreshing={resolve.isPending}
    />
  );
}

interface PlayerProps {
  response: ResolveResponse;
  posterUrl?: string;
  adFreeRequested: boolean;
  onEnableAdFree: () => void;
  onDisableAdFree: () => void;
  onRefreshSource: () => void;
  isRefreshing: boolean;
}

function Player({
  response,
  posterUrl,
  adFreeRequested,
  onEnableAdFree,
  onDisableAdFree,
  onRefreshSource,
  isRefreshing,
}: PlayerProps) {
  const servers = response.servers ?? [];
  const [selectedIndex, setSelectedIndex] = useState(0);

  useEffect(() => {
    setSelectedIndex(0);
  }, [response.resolved_at]);

  const selected = servers[selectedIndex];
  const gpu = useAdFreeGpu();
  const useHls = response.stream_kind === "hls" && servers.length > 0 && !!selected;
  // adFreeRequested but extraction failed — show a "couldn't extract" notice over iframe.
  const adFreeFailed = adFreeRequested && !useHls;

  return (
    <>
      {useHls && selected && isNative() ? (
        // Android APK ad-free path. We can't use hls.js here for two
        // reasons documented in detail elsewhere: (1) <video controls>
        // is Chromium shadow DOM and the D-pad cursor can't reach its
        // fullscreen button, and (2) hls.js's software decode pressures
        // the Pi 4's GPU image_reader. Hand off to the native ExoPlayer
        // Activity in VOD mode — it gets a real D-pad-navigable
        // controller bar and hardware decode for free, reusing the
        // proven IPTV plugin path. apiUrl() wraps the backend's relative
        // /stream/{id}/playlist.m3u8 — same reason as the HlsPlayer
        // branch below.
        // No key={selected.m3u8_url}: server-switch is handled in-place
        // via switchNativeIptvSource inside NativeVodPlayer's src-change
        // useEffect. Forcing a remount here defeats that and brings back
        // the codec-teardown race on Pi 4.
        <NativeVodPlayer
          src={selected.m3u8_url ?? ""}
          title={response.canonical_title}
          onFatalError={onRefreshSource}
        />
      ) : useHls && selected ? (
        // Browser dev path (pnpm dev). hls.js works fine with a real
        // mouse and the native <video controls> bar. apiUrl() prepends
        // VITE_FLIXPOP_BASE so the relative /stream/{id}/playlist.m3u8
        // resolves to the backend (in `pnpm dev` Vite also proxies, but
        // the helper is harmless either way).
        <AdFreeStream
          key={selected.m3u8_url}
          streamUrl={selected.m3u8_url ?? ""}
          title={response.canonical_title}
          posterUrl={posterUrl}
          onRefreshSource={onRefreshSource}
          isRefreshing={isRefreshing}
          servers={servers}
          selectedServer={selected.name}
          onServerChange={(name) => {
            const idx = servers.findIndex((s) => s.name === name);
            if (idx >= 0) setSelectedIndex(idx);
          }}
        />
      ) : (
        <PlayerFrame streamUrl={response.stream_url} title={response.canonical_title} />
      )}
      <div className="mx-auto max-w-6xl px-4 py-6 md:px-6">
        <h1 className="text-2xl font-semibold text-text-1">
          {response.canonical_title}
          {response.year ? <span className="ml-2 text-text-4">({response.year})</span> : null}
          {response.season != null && response.episode != null ? (
            <span className="ml-2 text-text-3">
              · S{response.season}E{response.episode}
            </span>
          ) : null}
        </h1>

        {/* Ad-free toggle — primary affordance the user came here for */}
        <div className="mt-4 flex flex-wrap items-center gap-3">
          {useHls ? (
            <button
              onClick={onDisableAdFree}
              className="inline-flex items-center gap-2 rounded-md border border-emerald-700/40 bg-emerald-900/30 px-3 py-1.5 text-sm font-medium text-emerald-300 hover:bg-emerald-900/50"
            >
              Ad-free on{gpu ? ` · ${gpu}` : ""}
              <XMarkIcon className="h-3.5 w-3.5 opacity-60" />
            </button>
          ) : (
            <button
              onClick={onEnableAdFree}
              disabled={isRefreshing}
              className="inline-flex items-center gap-2 rounded-md bg-accent px-3 py-1.5 text-sm font-medium text-white hover:bg-accent-hover disabled:opacity-50"
            >
              Ad-free{gpu ? ` · ${gpu}` : ""}
              <span className="text-[10px] uppercase tracking-wider opacity-70">
                ~30-75s
              </span>
            </button>
          )}
          {selected && (
            <span className="rounded bg-accent/20 px-2 py-0.5 text-xs text-accent">
              {selected.label} ({selected.name})
              {selected.is_4k && <span className="ml-1 text-amber-300">· 4K</span>}
            </span>
          )}
        </div>

        {adFreeFailed && (
          <div className="mt-3 rounded-md border border-amber-700/40 bg-amber-900/20 px-3 py-2 text-xs text-amber-300">
            Ad-free extraction failed for this title — VidFast may not have it on a
            scrapable source. Showing the regular player with ads.
          </div>
        )}

        <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-text-4">
          <span>
            imdb:{response.imdb_id} · tmdb:{response.tmdb_id} · {response.source}
          </span>
          <span
            className={
              useHls
                ? "rounded bg-emerald-900/40 px-2 py-0.5 text-emerald-300"
                : "rounded bg-amber-900/40 px-2 py-0.5 text-amber-300"
            }
          >
            {useHls
              ? `ad-free · ${servers.length} server${servers.length === 1 ? "" : "s"}`
              : "iframe"}
          </span>
        </div>
      </div>
    </>
  );
}
