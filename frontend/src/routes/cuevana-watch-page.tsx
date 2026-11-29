// Cuevana watch page. Iframes a provider embed URL directly so the user
// sees ONLY the player + provider's own quality/subtitle controls — no
// cuevana site chrome. A row of provider buttons above the player lets
// the user switch if the default embed fails.
//
// Series use a per-episode embed endpoint that returns FRESH URLs.
// The series-level /player endpoint returns stale S01E01 URLs (often
// 404) — see backend cuevana.py for the full story.
//
// Three reverse-engineered iframe rules learned from cuevana3.sc:
//   1) NO `sandbox` attribute. Providers like doodstream introspect the
//      iframe and refuse playback with "Sandbox not allowed" when one
//      is set. cuevana doesn't sandbox; neither do we.
//   2) `referrerpolicy="unsafe-url"` sends our app URL as the Referer.
//      Providers expect *some* referer; an empty one tends to 403.
//   3) `allow="autoplay; fullscreen; picture-in-picture; encrypted-media"`
//      — the standard set the provider players check via the Permissions
//      API. Without these their HTML5 video element will refuse to play
//      under autoplay or fail to enter fullscreen.

import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { SparklesIcon, XMarkIcon } from "@heroicons/react/24/outline";

import {
  cuevanaEmbed,
  cuevanaEpisodeEmbed,
  cuevanaEpisodeResolve,
  cuevanaEpisodes,
  secondSourceEpisodes,
  cuevanaResolve,
  type CuevanaEmbed,
  type CuevanaEmbedResponse,
  type CuevanaEpisodesResponse,
  type SecondSourceEpisodesResponse,
  type CuevanaItem,
  type CuevanaResolveResponse,
} from "@/api/cuevana";
import {
  repelisplusEmbed,
  repelisplusResolve,
  type RepelisplusEmbedsResponse,
  type RepelisplusResolveResponse,
} from "@/api/repelisplus";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { VirtualCursor } from "@/components/virtual-cursor";
import { HlsPlayer } from "@/features/player/hls-player";
import { NativeVodPlayer } from "@/features/player/native-vod-player";
import { apiUrl } from "@/lib/api-base";
import { cn } from "@/lib/cn";
import { isNative } from "@/lib/native";

interface Props {
  type: "movie" | "series";
}

export function CuevanaWatchPage({ type }: Props) {
  // ALL hooks must come before any conditional return — Rules of Hooks.
  // Putting useCallback / useNavigate after the early-return below would
  // make the hook count vary across renders and throw "rendered fewer
  // hooks than expected" under StrictMode + a route change.
  const params = useParams<{ postId: string; season?: string; episode?: string }>();
  const location = useLocation();
  const navigate = useNavigate();

  const postId = Number(params.postId);
  // Default to S01E01 when episode route params are absent.
  const season = Number(params.season ?? 1);
  const episode = Number(params.episode ?? 1);
  const passedItem =
    (location.state as { cuevanaItem?: CuevanaItem } | null)?.cuevanaItem;
  const backHref =
    type === "movie"
      ? `/cuevana/movie/${postId}`
      : `/cuevana/series/${postId}`;

  // `passedItem` only exists when the user arrived via router state from a
  // catalog page. On a direct link, a hard refresh, or a click from the
  // PelisPlusHD episode list (whose rows carry no cuevana item), it is
  // undefined — and the entire second-source branch below was gated on
  // `passedItem?.title`, so the user hit the dead-end
  // "Sin un título no podemos buscar" prompt even though the episode exists
  // on the second source.
  //
  // Recover the series name from any cuevana episode slug, which is formatted
  // `/ver-el-episodio/{id}/episodio-{N}-de-{series-name}-temporada-{S}/`.
  // Only fetched when we actually lack a title, so the common path is unchanged.
  const titleFallbackQuery = useQuery<CuevanaEpisodesResponse>({
    queryKey: ["cuevana", "episodes", postId],
    queryFn: ({ signal }) => cuevanaEpisodes(postId, signal),
    enabled: type === "series" && !passedItem?.title && Number.isFinite(postId),
    staleTime: 5 * 60_000,
    retry: false,
  });
  const effectiveTitle = useMemo(() => {
    if (passedItem?.title) return passedItem.title;
    for (const s of titleFallbackQuery.data?.seasons ?? []) {
      for (const ep of s) {
        const m = /episodio-\d+-de-(.+)-temporada-\d+/i.exec(ep.slug ?? "");
        if (m) return m[1].replace(/-/g, " ").trim();
      }
    }
    return undefined;
  }, [passedItem?.title, titleFallbackQuery.data]);
  const releaseYear = passedItem?.release
    ? Number((passedItem.release.match(/(\d{4})/) ?? [])[1])
    : undefined;

  // VirtualCursor (D-pad cursor on Android TV) overlays the page so a
  // user on a TV remote can move a virtual mouse over the iframe and
  // our chrome. Without it the iframe captures all D-pad presses and
  // the user can't navigate back, switch provider, or change episode.
  // Mirrors the TMDB /watch page setup. onBack is an explicit Router
  // nav (not history.back) because provider ad iframes push composite
  // history entries.
  const onBack = useCallback(
    () => navigate(backHref, { state: { cuevanaItem: passedItem } }),
    [navigate, backHref, passedItem],
  );

  // Iframe is the default UX; users opt into ad-free with the button.
  // Ad-free spends ~10-25s in patchright extracting a direct stream
  // URL, so we never enable it by default.
  const [adFree, setAdFree] = useState(false);

  // Lift the embed query here so the toggle, Player, and AdFreePlayer
  // share one source of truth. When `embeds` is empty (some cuevana
  // titles have no providers uploaded) we surface a clean "no streams"
  // banner and hide ad-free entirely instead of opening a confusing
  // iframe to cuevana's own "no servers" page.
  const embedsQuery = useQuery<CuevanaEmbedResponse>({
    queryKey:
      type === "movie"
        ? ["cuevana", "embed", "movie", postId, passedItem?.cuevana_path ?? ""]
        : ["cuevana", "embed", "series", postId, season, episode],
    queryFn: ({ signal }) =>
      type === "movie"
        ? cuevanaEmbed(postId, { path: passedItem?.cuevana_path }, signal)
        : cuevanaEpisodeEmbed(
            postId,
            season,
            episode,
            { path: passedItem?.cuevana_path },
            signal,
          ),
    staleTime: 60_000,
    enabled: Number.isFinite(postId),
  });
  const hasEmbeds = (embedsQuery.data?.embeds.length ?? 0) > 0;
  const embedsLoading = embedsQuery.isLoading;

  if (!Number.isFinite(postId)) {
    return <ErrorState error={new Error("ID inválido")} />;
  }

  return (
    <>
      <div className="mx-auto max-w-6xl space-y-4 py-6 safe-px-4 md:safe-px-6">
        <div className="flex items-center justify-between gap-4">
          <Link
            to={backHref}
            state={{ cuevanaItem: passedItem }}
            className="inline-flex items-center gap-1 text-sm text-text-3 hover:text-text-1"
          >
            ← Volver
          </Link>
          <span className="rounded bg-emerald-900/40 px-2 py-0.5 text-xs text-emerald-300">
            ES{type === "series" ? ` · S${season}E${episode}` : ""}
          </span>
        </div>
        {!embedsLoading && !hasEmbeds && effectiveTitle ? (
          // Cuevana has zero embeds — switch the whole stage to the
          // repelisplus second-source. Same UX shape: iframe default,
          // ad-free opt-in, provider chip switching.
          <RepelisplusBranch
            type={type}
            title={effectiveTitle}
            year={releaseYear}
            season={season}
            episode={episode}
          />
        ) : adFree ? (
          <AdFreePlayer
            type={type}
            postId={postId}
            season={season}
            episode={episode}
            cuevanaPath={passedItem?.cuevana_path}
            title={effectiveTitle}
            year={releaseYear}
            onDisable={() => setAdFree(false)}
          />
        ) : !embedsLoading && !hasEmbeds ? (
          // No cuevana embeds AND no title (cold load) — can't search
          // repelisplus without a title. Show a dead-end message.
          <RepelisplusFallbackPrompt
            type={type}
            season={season}
            episode={episode}
            hasTitle={false}
            onTry={() => undefined}
          />
        ) : (
          <>
            <Player
              type={type}
              postId={postId}
              season={season}
              episode={episode}
              cuevanaPath={passedItem?.cuevana_path}
            />
            <AdFreeToggle onEnable={() => setAdFree(true)} />
          </>
        )}
        {type === "series" && (
          <EpisodePicker
            postId={postId}
            currentSeason={season}
            currentEpisode={episode}
            passedItem={passedItem}
          />
        )}
        <Info item={passedItem} type={type} season={season} episode={episode} />
      </div>
      <VirtualCursor onBack={onBack} />
    </>
  );
}

function RepelisplusBranch({
  type,
  title,
  year,
  season,
  episode,
}: {
  type: "movie" | "series";
  title: string;
  year: number | undefined;
  season: number;
  episode: number;
}) {
  const [adFree, setAdFree] = useState(false);
  const embedsQuery = useQuery<RepelisplusEmbedsResponse>({
    queryKey:
      type === "movie"
        ? ["repelisplus", "embed", "movie", title]
        : ["repelisplus", "embed", "series", title, season, episode],
    queryFn: ({ signal }) =>
      repelisplusEmbed(
        type === "movie"
          ? { title, year, type: "movie" }
          : { title, year, type: "series", season, episode },
        signal,
      ),
    staleTime: 10 * 60_000,
    retry: false,
  });

  if (embedsQuery.isLoading) {
    return (
      <div className="py-12">
        <LoadingSpinner />
        <div className="mt-4 text-center text-sm text-text-4">
          Cuevana sin reproductores — buscando en repelisplus.buzz como segunda
          fuente. Puede tardar ~15-30s la primera vez (challenge de Cloudflare).
        </div>
      </div>
    );
  }
  if (embedsQuery.error || !embedsQuery.data) {
    return (
      <div className="space-y-3">
        <ErrorState
          error={
            embedsQuery.error ??
            new Error("Repelisplus tampoco tiene este título")
          }
          onRetry={() => embedsQuery.refetch()}
        />
        <div className="rounded-md border border-bg-3 bg-bg-1 p-3 text-xs text-text-3">
          Probado: cuevana3 (sin embeds) → repelisplus (sin resultado). No
          encontramos este título en nuestras dos fuentes.
        </div>
      </div>
    );
  }
  const { embeds, iframe_url } = embedsQuery.data;
  if (embeds.length === 0) {
    return (
      <div className="rounded-lg border border-amber-700/40 bg-amber-900/20 p-6 text-center">
        <div className="text-base font-medium text-amber-300">
          Sin reproductores en cuevana ni en repelisplus
        </div>
        <div className="mt-2 text-sm text-text-3">
          Repelisplus encontró la página pero no tiene reproductores cargados
          para {type === "series" ? `S${season}E${episode}` : "este título"}.
        </div>
      </div>
    );
  }
  if (adFree) {
    return (
      <RepelisplusAdFreePlayer
        type={type}
        title={title}
        year={year}
        season={season}
        episode={episode}
        embeds={embeds}
        onDisable={() => setAdFree(false)}
      />
    );
  }
  return (
    <>
      <RepelisplusIframePlayer
        embeds={embeds}
        fallbackIframeUrl={iframe_url}
      />
      <AdFreeToggle onEnable={() => setAdFree(true)} />
    </>
  );
}

function RepelisplusIframePlayer({
  embeds,
  fallbackIframeUrl,
}: {
  embeds: CuevanaEmbed[];
  fallbackIframeUrl: string;
}) {
  const [selectedUrl, setSelectedUrl] = useState<string>(
    embeds[0]?.url ?? fallbackIframeUrl,
  );
  useEffect(() => {
    setSelectedUrl(embeds[0]?.url ?? fallbackIframeUrl);
  }, [embeds, fallbackIframeUrl]);

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-4">
        <span className="rounded bg-amber-900/40 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-amber-300">
          repelisplus
        </span>
        <span>· {embeds.length} reproductor{embeds.length === 1 ? "" : "es"}</span>
      </div>
      {embeds.length > 1 && (
        <div className="flex flex-wrap items-center gap-2">
          {embeds.map((e) => {
            const active = e.url === selectedUrl;
            return (
              <button
                key={e.url}
                type="button"
                onClick={() => setSelectedUrl(e.url)}
                className={cn(
                  "rounded-md px-3 py-1 text-xs font-medium transition",
                  active
                    ? "bg-accent text-white"
                    : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
                )}
              >
                {prettyServer(e.server)}
              </button>
            );
          })}
        </div>
      )}
      <div className="relative w-full overflow-hidden rounded-lg bg-black">
        <div className="aspect-video">
          <iframe
            key={selectedUrl}
            src={selectedUrl}
            title="Reproductor (repelisplus)"
            className="h-full w-full"
            allow="autoplay; fullscreen; picture-in-picture; encrypted-media"
            allowFullScreen
            referrerPolicy="unsafe-url"
          />
        </div>
      </div>
    </div>
  );
}

function RepelisplusAdFreePlayer({
  type,
  title,
  year,
  season,
  episode,
  embeds,
  onDisable,
}: {
  type: "movie" | "series";
  title: string;
  year: number | undefined;
  season: number;
  episode: number;
  embeds: CuevanaEmbed[];
  onDisable: () => void;
}) {
  const { data, isLoading, error, refetch } = useQuery<RepelisplusResolveResponse>({
    queryKey:
      type === "movie"
        ? ["repelisplus", "resolve", "movie", title]
        : ["repelisplus", "resolve", "series", title, season, episode],
    queryFn: ({ signal }) =>
      repelisplusResolve(
        type === "movie"
          ? { title, year, type: "movie" }
          : { title, year, type: "series", season, episode },
        signal,
      ),
    staleTime: 5 * 60_000,
    retry: false,
  });

  if (isLoading) {
    return (
      <div className="py-12">
        <LoadingSpinner />
        <div className="mt-4 text-center text-sm text-text-4">
          Extrayendo stream sin anuncios desde repelisplus… puede tardar ~25-45s
          (incluye challenge de Cloudflare la primera vez).
        </div>
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="space-y-3">
        <ErrorState
          error={error ?? new Error("Extracción de repelisplus falló")}
          onRetry={() => refetch()}
        />
        <button
          type="button"
          onClick={onDisable}
          className="inline-flex items-center gap-2 rounded-md bg-bg-2 px-3 py-1.5 text-xs text-text-3 hover:bg-bg-3 hover:text-text-1"
        >
          ← Volver al reproductor con anuncios
        </button>
      </div>
    );
  }
  const fullUrl = apiUrl(data.stream_url);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-4">
        <button
          type="button"
          onClick={onDisable}
          className="inline-flex items-center gap-1 rounded-md border border-emerald-700/40 bg-emerald-900/30 px-2 py-1 font-medium text-emerald-300 hover:bg-emerald-900/50"
        >
          <SparklesIcon className="h-3.5 w-3.5" />
          Sin anuncios
          <XMarkIcon className="h-3 w-3 opacity-60" />
        </button>
        <span className="rounded bg-amber-900/40 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-amber-300">
          repelisplus
        </span>
        {data.upstream_host ? (
          <span className="opacity-60">· {data.upstream_host}</span>
        ) : null}
      </div>
      {data.kind === "hls" && isNative() ? (
        // No key={fullUrl} — NativeVodPlayer does in-place source
        // switching via switchNativeIptvSource when src changes, so
        // forcing a React remount here would defeat that and bring
        // back the Activity-teardown crash on provider switching.
        <NativeVodPlayer
          src={fullUrl}
          title={type === "movie" ? title : `${title} S${season}E${episode}`}
          onFatalError={() => refetch()}
        />
      ) : data.kind === "hls" ? (
        <HlsPlayer
          key={fullUrl}
          m3u8Url={fullUrl}
          title={type === "movie" ? title : `S${season}E${episode}`}
          onRefreshSource={() => refetch()}
          isRefreshing={isLoading}
        />
      ) : (
        <div className="relative w-full overflow-hidden rounded-lg bg-black">
          <div className="aspect-video">
            <video
              key={fullUrl}
              src={fullUrl}
              controls
              autoPlay
              playsInline
              className="h-full w-full"
            />
          </div>
        </div>
      )}
      {/* embeds reference is currently informational only — chip
          switching during ad-free would require re-extracting against
          a specific provider, which the current /repelisplus/resolve
          endpoint doesn't support (it failovers internally). */}
      {embeds.length > 1 && (
        <div className="text-xs text-text-4">
          Proveedores disponibles: {embeds.map((e) => prettyServer(e.server)).join(", ")}
        </div>
      )}
    </div>
  );
}

function RepelisplusFallbackPrompt({
  type,
  season,
  episode,
  hasTitle,
  onTry,
}: {
  type: "movie" | "series";
  season: number;
  episode: number;
  hasTitle: boolean;
  onTry: () => void;
}) {
  return (
    <div className="rounded-lg border border-amber-700/40 bg-amber-900/20 p-6 text-center">
      <div className="text-base font-medium text-amber-300">
        Cuevana no tiene reproductores para este {type === "series"
          ? `episodio (S${season}E${episode})`
          : "título"}
      </div>
      <div className="mt-2 text-sm text-text-3">
        {hasTitle
          ? "Podemos probar con repelisplus.buzz como segunda fuente — la extracción tarda ~20-40s porque incluye un challenge de Cloudflare."
          : "Sin un título no podemos buscar en repelisplus. Abre desde el catálogo para incluir metadata."}
      </div>
      {hasTitle && (
        <button
          type="button"
          onClick={onTry}
          className="mt-4 inline-flex items-center gap-2 rounded-md bg-accent px-4 py-2 text-sm font-medium text-white hover:bg-accent-hover"
        >
          <SparklesIcon className="h-4 w-4" />
          Probar repelisplus
          <span className="text-[10px] uppercase tracking-wider opacity-70">
            ~20-40s
          </span>
        </button>
      )}
    </div>
  );
}

function AdFreeToggle({ onEnable }: { onEnable: () => void }) {
  // Visual mirror of the TMDB watch page's "Try ad-free mode" button.
  // Wait time messaging matches what cuevana extraction actually takes
  // (~10-25s for the patchright-driven path, slower than VidFast's
  // ~30-75s because cuevana's pages have less ad chrome).
  return (
    <div className="flex flex-wrap items-center gap-3">
      <button
        type="button"
        onClick={onEnable}
        className="inline-flex items-center gap-2 rounded-md bg-accent px-3 py-1.5 text-sm font-medium text-white hover:bg-accent-hover"
      >
        <SparklesIcon className="h-4 w-4" />
        Modo sin anuncios
        <span className="text-[10px] uppercase tracking-wider opacity-70">
          ~10-25s
        </span>
      </button>
      <span className="text-xs text-text-4">
        Extrae el stream directo — sin anuncios, sin reproductor del proveedor.
      </span>
    </div>
  );
}

function AdFreePlayer({
  type,
  postId,
  season,
  episode,
  cuevanaPath,
  title,
  year,
  onDisable,
}: {
  type: "movie" | "series";
  postId: number;
  season: number;
  episode: number;
  cuevanaPath: string | undefined;
  title: string | undefined;
  year: number | undefined;
  onDisable: () => void;
}) {
  // The current "preferred" server (chip the user picked, if any).
  // null = let the backend's failover order decide (streamwish first).
  // Different providers serve from different CDNs — some carry the
  // 1xbet watermark, others don't; the chip row lets the user switch.
  const [preferred, setPreferred] = useState<string | null>(null);

  // 1. Embed list — same query the iframe player uses. Drives the
  // provider chip row above the ad-free player so the user can see
  // and pick a specific source.
  const embedsQuery = useQuery<CuevanaEmbedResponse>({
    queryKey:
      type === "movie"
        ? ["cuevana", "embed", "movie", postId, cuevanaPath ?? ""]
        : ["cuevana", "embed", "series", postId, season, episode],
    queryFn: ({ signal }) =>
      type === "movie"
        ? cuevanaEmbed(postId, { path: cuevanaPath }, signal)
        : cuevanaEpisodeEmbed(postId, season, episode, { path: cuevanaPath }, signal),
    staleTime: 60_000,
  });

  // 2. Ad-free resolution. Re-keyed on `preferred` so switching
  // providers refires extraction with `?preferred=<server>`.
  // title + year are passed so the backend can search repelisplus
  // as a fallback when cuevana returns empty embeds (Family Guy etc).
  const { data, isLoading, error, refetch } = useQuery<CuevanaResolveResponse>({
    queryKey:
      type === "movie"
        ? ["cuevana", "resolve", "movie", postId, cuevanaPath ?? "", preferred ?? "", title ?? ""]
        : ["cuevana", "resolve", "series", postId, season, episode, cuevanaPath ?? "", preferred ?? "", title ?? ""],
    queryFn: ({ signal }) =>
      type === "movie"
        ? cuevanaResolve(
            postId,
            {
              path: cuevanaPath,
              preferred: preferred ?? undefined,
              title,
              year,
            },
            signal,
          )
        : cuevanaEpisodeResolve(
            postId,
            season,
            episode,
            {
              path: cuevanaPath,
              preferred: preferred ?? undefined,
              title,
              year,
            },
            signal,
          ),
    staleTime: 5 * 60_000,
    retry: false,
  });

  const { spanishEmbeds, otherEmbeds } = useMemo(() => {
    const sp: CuevanaEmbed[] = [];
    const ot: CuevanaEmbed[] = [];
    for (const e of embedsQuery.data?.embeds ?? []) {
      const a = (e.audio ?? "").toLowerCase();
      // Hide vimeos — the backend filters it out of the ad-free
      // failover anyway (its segments are IP-bound and 403 the
      // proxy). Don't dangle a broken chip in the UI.
      if (e.server.toLowerCase().includes("vimeos")) continue;
      if (a.includes("spanish") || a.includes("latin") || a.includes("español")) {
        sp.push(e);
      } else {
        ot.push(e);
      }
    }
    return { spanishEmbeds: sp, otherEmbeds: ot };
  }, [embedsQuery.data]);

  // When cuevana has no embeds for this title, extraction skips
  // straight to the repelisplus fallback (~25-40s including CF
  // challenge). Set expectation accordingly.
  const cuevanaHasZeroEmbeds =
    !embedsQuery.isLoading && (embedsQuery.data?.embeds.length ?? 0) === 0;
  if (isLoading) {
    return (
      <div className="py-12">
        <LoadingSpinner />
        <div className="mt-4 text-center text-sm text-text-4">
          {cuevanaHasZeroEmbeds
            ? "Cuevana sin reproductores — probando repelisplus.buzz como segunda fuente. Tarda ~25-40s (incluye challenge de Cloudflare)."
            : "Extrayendo stream sin anuncios… puede tardar ~10-25s."}
        </div>
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="space-y-3">
        <ErrorState
          error={error ?? new Error("No se pudo extraer el stream")}
          onRetry={() => refetch()}
        />
        <button
          type="button"
          onClick={onDisable}
          className="inline-flex items-center gap-2 rounded-md bg-bg-2 px-3 py-1.5 text-xs text-text-3 hover:bg-bg-3 hover:text-text-1"
        >
          ← Volver al reproductor con anuncios
        </button>
      </div>
    );
  }

  // For HLS we hand the proxy URL to NativeVodPlayer (APK ExoPlayer)
  // or HlsPlayer (browser). For mp4 we use a plain <video> element —
  // ExoPlayer can also do mp4 byte-range playback so the native path
  // works for both kinds.
  const fullUrl = apiUrl(data.stream_url);
  // Render provider chips. Clicking a chip sets `preferred` which
  // re-fires the resolve query — different providers carry different
  // upstream watermarks (streamwish has 1xbet overlay, voe/vidhide
  // are usually cleaner). The active chip is the provider currently
  // serving the stream (data.provider_used after normalization).
  const activeServer = (data.provider_used || "").toLowerCase();
  const pickProvider = (server: string) => setPreferred(server);
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-4">
        <button
          type="button"
          onClick={onDisable}
          className="inline-flex items-center gap-1 rounded-md border border-emerald-700/40 bg-emerald-900/30 px-2 py-1 font-medium text-emerald-300 hover:bg-emerald-900/50"
        >
          <SparklesIcon className="h-3.5 w-3.5" />
          Sin anuncios
          <XMarkIcon className="h-3 w-3 opacity-60" />
        </button>
        {/* Source badge: cuevana3 (default) or repelisplus (fallback
            when cuevana had no embeds). */}
        <span
          className={cn(
            "rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider",
            data.source === "repelisplus"
              ? "bg-amber-900/40 text-amber-300"
              : "bg-bg-2 text-text-3",
          )}
        >
          {data.source === "repelisplus" ? "repelisplus" : "cuevana3"}
        </span>
        <span>
          vía <span className="text-text-2">{prettyServer(data.provider_used)}</span>
          {data.upstream_host ? (
            <span className="opacity-60"> · {data.upstream_host}</span>
          ) : null}
        </span>
        {data.cached ? (
          <span className="rounded bg-bg-2 px-1.5 py-0.5 text-[10px] uppercase tracking-wider opacity-70">
            cache
          </span>
        ) : null}
      </div>
      {(spanishEmbeds.length + otherEmbeds.length) > 1 && (
        <div className="space-y-2">
          {spanishEmbeds.length > 0 && (
            <AdFreeProviderRow
              label="Español"
              accent="text-emerald-300"
              embeds={spanishEmbeds}
              activeServer={activeServer}
              onPick={pickProvider}
            />
          )}
          {otherEmbeds.length > 0 && (
            <AdFreeProviderRow
              label="English"
              accent="text-sky-300"
              embeds={otherEmbeds}
              activeServer={activeServer}
              onPick={pickProvider}
            />
          )}
        </div>
      )}
      {data.kind === "hls" && isNative() ? (
        // No key={fullUrl}: see NativeVodPlayer's in-place src-change
        // useEffect. Forcing a remount on every URL change defeats
        // switchNativeIptvSource and resurrects the codec-race crash.
        <NativeVodPlayer
          src={fullUrl}
          title={type === "movie" ? `Cuevana #${postId}` : `Cuevana S${season}E${episode}`}
          onFatalError={() => refetch()}
        />
      ) : data.kind === "hls" ? (
        <HlsPlayer
          key={fullUrl}
          m3u8Url={fullUrl}
          title={type === "movie" ? `Cuevana #${postId}` : `S${season}E${episode}`}
          onRefreshSource={() => refetch()}
          isRefreshing={isLoading}
        />
      ) : (
        // MP4 (doodstream) — plain <video> with the proxy URL.
        <div className="relative w-full overflow-hidden rounded-lg bg-black">
          <div className="aspect-video">
            <video
              key={fullUrl}
              src={fullUrl}
              controls
              autoPlay
              playsInline
              className="h-full w-full"
            />
          </div>
        </div>
      )}
    </div>
  );
}

function Player({
  type,
  postId,
  season,
  episode,
  cuevanaPath,
}: {
  type: "movie" | "series";
  postId: number;
  season: number;
  episode: number;
  cuevanaPath: string | undefined;
}) {
  // Two query keys: movies use /title/{id}/embed (doo.lat wrapped),
  // series use /title/{id}/episode/{s}/{e}/embed (fresh per-episode URLs).
  const { data, isLoading, error, refetch } = useQuery<CuevanaEmbedResponse>({
    queryKey:
      type === "movie"
        ? ["cuevana", "embed", "movie", postId, cuevanaPath ?? ""]
        : ["cuevana", "embed", "series", postId, season, episode],
    queryFn: ({ signal }) =>
      type === "movie"
        ? cuevanaEmbed(postId, { path: cuevanaPath }, signal)
        : cuevanaEpisodeEmbed(postId, season, episode, { path: cuevanaPath }, signal),
    staleTime: 60_000,
  });

  const [selectedUrl, setSelectedUrl] = useState<string | null>(null);
  // Reset selection when the underlying recommended URL changes (e.g.
  // user navigates to a new episode within the same series).
  useEffect(() => {
    if (data?.recommended_url) {
      setSelectedUrl(data.recommended_url);
    } else if (data && data.embeds.length === 0) {
      setSelectedUrl(data.cuevana_iframe_url);
    }
  }, [data]);

  const { spanish, other } = useMemo(() => {
    const sp: CuevanaEmbed[] = [];
    const ot: CuevanaEmbed[] = [];
    for (const e of data?.embeds ?? []) {
      const a = (e.audio ?? "").toLowerCase();
      if (a.includes("spanish") || a.includes("latin") || a.includes("español")) {
        sp.push(e);
      } else {
        ot.push(e);
      }
    }
    return { spanish: sp, other: ot };
  }, [data]);

  useEffect(() => {
    if (data) document.title = "Reproductor — TeleFlix";
  }, [data]);

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data || !selectedUrl) return null;

  return (
    <div className="space-y-3">
      {data.embeds.length > 1 && (
        <div className="space-y-2">
          {spanish.length > 0 && (
            <ProviderRow
              label="Español"
              accent="text-emerald-300"
              embeds={spanish}
              selectedUrl={selectedUrl}
              onPick={setSelectedUrl}
            />
          )}
          {other.length > 0 && (
            <ProviderRow
              label="English"
              accent="text-sky-300"
              embeds={other}
              selectedUrl={selectedUrl}
              onPick={setSelectedUrl}
            />
          )}
        </div>
      )}
      <div className="relative w-full overflow-hidden rounded-lg bg-black">
        <div className="aspect-video">
          {/* No `sandbox` attribute — providers (doodstream especially)
              refuse playback when they detect one. The same-origin
              policy still isolates the iframe from our app.
              referrerpolicy=unsafe-url sends our app's URL as Referer;
              providers reject empty Referer. */}
          <iframe
            key={selectedUrl}
            src={selectedUrl}
            title="Reproductor"
            className="h-full w-full"
            allow="autoplay; fullscreen; picture-in-picture; encrypted-media"
            allowFullScreen
            referrerPolicy="unsafe-url"
          />
        </div>
      </div>
    </div>
  );
}

function AdFreeProviderRow({
  label,
  accent,
  embeds,
  activeServer,
  onPick,
}: {
  label: string;
  accent: string;
  embeds: CuevanaEmbed[];
  activeServer: string;
  onPick: (server: string) => void;
}) {
  // De-duplicate by canonical server name — cuevana sometimes lists
  // multiple URLs for the same server (different audio tracks). For
  // the ad-free chip row we only need ONE chip per provider; backend
  // `preferred=streamwish` matches whichever embed of that server
  // its failover picks.
  const seen = new Set<string>();
  const unique: CuevanaEmbed[] = [];
  for (const e of embeds) {
    const k = e.server.toLowerCase();
    if (!seen.has(k)) {
      seen.add(k);
      unique.push(e);
    }
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className={cn("text-xs font-semibold uppercase tracking-wider", accent)}>
        {label}
      </span>
      {unique.map((e) => {
        const active = e.server.toLowerCase() === activeServer;
        return (
          <button
            key={e.server}
            type="button"
            onClick={() => onPick(e.server)}
            className={cn(
              "rounded-md px-3 py-1 text-xs font-medium transition",
              active
                ? "bg-accent text-white"
                : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
            )}
            title={`Re-extraer vía ${prettyServer(e.server)}`}
          >
            {prettyServer(e.server)}
          </button>
        );
      })}
    </div>
  );
}

function ProviderRow({
  label,
  accent,
  embeds,
  selectedUrl,
  onPick,
}: {
  label: string;
  accent: string;
  embeds: CuevanaEmbed[];
  selectedUrl: string;
  onPick: (url: string) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className={cn("text-xs font-semibold uppercase tracking-wider", accent)}>
        {label}
      </span>
      {embeds.map((e) => {
        const active = e.url === selectedUrl;
        return (
          <button
            key={e.url}
            type="button"
            onClick={() => onPick(e.url)}
            className={cn(
              "rounded-md px-3 py-1 text-xs font-medium transition",
              active
                ? "bg-accent text-white"
                : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
            )}
          >
            {prettyServer(e.server)}
            {e.quality ? <span className="ml-1 opacity-60">· {e.quality}</span> : null}
          </button>
        );
      })}
    </div>
  );
}

function EpisodePicker({
  postId,
  currentSeason,
  currentEpisode,
  passedItem,
}: {
  postId: number;
  currentSeason: number;
  currentEpisode: number;
  passedItem: CuevanaItem | undefined;
}) {
  const navigate = useNavigate();
  const cuevanaQuery = useQuery<CuevanaEpisodesResponse>({
    queryKey: ["cuevana", "episodes", postId],
    queryFn: ({ signal }) => cuevanaEpisodes(postId, signal),
    staleTime: 5 * 60_000,
  });

  // This switcher used to render cuevana's index only, so a user who picked
  // PelisPlusHD on the detail page lost the full episode list the moment they
  // started watching — back to 11 gap-ridden entries instead of 81.
  //
  // Same title recovery as the page shell: `passedItem` is absent on a direct
  // link or when the click came from the PelisPlusHD list, so fall back to
  // parsing the series name out of a cuevana episode slug.
  const title = useMemo(() => {
    if (passedItem?.title) return passedItem.title;
    for (const s of cuevanaQuery.data?.seasons ?? []) {
      for (const ep of s) {
        const m = /episodio-\d+-de-(.+)-temporada-\d+/i.exec(ep.slug ?? "");
        if (m) return m[1].replace(/-/g, " ").trim();
      }
    }
    return undefined;
  }, [passedItem?.title, cuevanaQuery.data]);

  const altQuery = useQuery<SecondSourceEpisodesResponse>({
    queryKey: ["second-source", "episodes", title],
    queryFn: ({ signal }) => secondSourceEpisodes(title as string, signal),
    enabled: Boolean(title),
    staleTime: 30 * 60_000,
    retry: false,
  });

  const cuevanaCount = cuevanaQuery.data?.total_episodes ?? 0;
  const altCount = altQuery.data?.total_episodes ?? 0;
  // Default to whichever index is actually more complete — that is the whole
  // point of the second source — but let the user flip back.
  const [preferAlt, setPreferAlt] = useState<boolean | null>(null);
  const useAlt = preferAlt ?? altCount > cuevanaCount;

  const data = (useAlt ? altQuery.data : cuevanaQuery.data) as
    | CuevanaEpisodesResponse
    | undefined;
  if (!data) return null;

  // Episodes of the active season (preserving source order).
  const seasonEps =
    data.seasons.find((s) => s.length > 0 && s[0].season_number === currentSeason) ?? [];
  const allSeasonNums = data.seasons
    .filter((s) => s.length > 0)
    .map((s) => s[0].season_number);
  if (allSeasonNums.length === 0) return null;

  const go = (s: number, e: number) =>
    navigate(`/watch/cuevana/series/${postId}/${s}/${e}`, {
      state: { cuevanaItem: passedItem },
    });

  return (
    <div className="space-y-2 rounded-md border border-bg-3 bg-bg-1 p-3">
      {altCount > 0 && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-semibold uppercase tracking-wider text-text-4">
            Fuente
          </span>
          {([[false, "Cuevana", cuevanaCount], [true, "PelisPlusHD", altCount]] as const).map(
            ([alt, label, count]) => (
              <button
                key={label}
                type="button"
                onClick={() => setPreferAlt(alt)}
                className={cn(
                  "rounded-md px-2.5 py-1 text-xs font-medium transition",
                  useAlt === alt
                    ? "bg-accent text-white"
                    : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
                )}
              >
                {label} ({count})
              </button>
            ),
          )}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold uppercase tracking-wider text-text-4">
          Temporada
        </span>
        {allSeasonNums.map((n) => (
          <button
            key={n}
            type="button"
            onClick={() => go(n, 1)}
            className={cn(
              "rounded-md px-2.5 py-1 text-xs font-medium transition",
              n === currentSeason
                ? "bg-accent text-white"
                : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
            )}
          >
            T{n}
          </button>
        ))}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold uppercase tracking-wider text-text-4">
          Episodio
        </span>
        {seasonEps.map((ep) => {
          const active =
            ep.season_number === currentSeason && ep.episode_number === currentEpisode;
          return (
            <button
              key={`${ep.season_number}-${ep.episode_number}`}
              type="button"
              onClick={() => go(ep.season_number, ep.episode_number)}
              title={ep.name}
              className={cn(
                "rounded-md px-2.5 py-1 text-xs font-medium transition",
                active
                  ? "bg-accent text-white"
                  : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1",
              )}
            >
              E{ep.episode_number}
            </button>
          );
        })}
      </div>
    </div>
  );
}

function prettyServer(s: string): string {
  switch (s.toLowerCase()) {
    case "voesx":
      return "VOE";
    case "doodstream":
      return "Dood";
    case "streamtape":
      return "Streamtape";
    case "streamwish":
      return "StreamWish";
    case "filemoon":
      return "Filemoon";
    case "vidhide":
      return "VidHide";
    case "netu":
      return "Netu";
    default:
      return s.charAt(0).toUpperCase() + s.slice(1);
  }
}

function Info({
  item,
  type,
  season,
  episode,
}: {
  item: CuevanaItem | undefined;
  type: "movie" | "series";
  season: number;
  episode: number;
}) {
  if (!item) return null;
  return (
    <div className="space-y-1">
      <h1 className="text-xl font-semibold text-text-1">{item.title}</h1>
      <div className="text-xs text-text-4">
        {type === "movie"
          ? `Película${item.release ? ` · ${item.release.slice(0, 4)}` : ""}`
          : `Serie · T${season} E${episode}`}
      </div>
    </div>
  );
}
