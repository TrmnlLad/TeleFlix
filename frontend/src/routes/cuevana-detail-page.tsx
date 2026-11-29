// Cuevana title detail page — minimal twin of /title/movie/:id and
// /title/tv/:id but powered by cuevana data.
//
// Movies: poster + title + "Watch" → /watch/cuevana/movie/:id
// Series: episode list grouped by season, "Watch" per episode →
//         /watch/cuevana/series/:id/:season/:episode
//         (the watch page hits cuevana's per-episode REST endpoint
//         which returns FRESH per-episode provider URLs.)

import { useMemo, useState, type ReactNode } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { PlayIcon } from "@heroicons/react/24/solid";
import { InformationCircleIcon, StarIcon } from "@heroicons/react/24/outline";

import {
  cuevanaEpisodes,
  secondSourceEpisodes,
  type CuevanaEpisodesResponse,
  type CuevanaItem,
  type SecondSourceEpisodesResponse,
} from "@/api/cuevana";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";

interface Props {
  type: "movie" | "series";
}

export function CuevanaDetailPage({ type }: Props) {
  const params = useParams<{ postId: string }>();
  const postId = Number(params.postId);
  const location = useLocation();
  // The list pages pass the full item via router state — saves a round-trip.
  const passedItem = (location.state as { cuevanaItem?: CuevanaItem } | null)?.cuevanaItem;

  if (!Number.isFinite(postId)) {
    return <ErrorState error={new Error("ID inválido")} />;
  }

  return (
    <div className="mx-auto max-w-6xl space-y-6 py-8 safe-px-4 md:safe-px-6">
      <Header item={passedItem} postId={postId} type={type} />
      {type === "series" ? (
        <EpisodesSection postId={postId} item={passedItem} />
      ) : (
        <div className="rounded-lg border border-bg-3 bg-bg-1 p-4 text-sm text-text-3">
          <InformationCircleIcon className="mr-1 inline h-4 w-4 align-text-bottom" />
          Reproductor en español vía iframe — soporta el catálogo completo de cuevana3.
          La descarga directa sin anuncios viene en una próxima versión.
        </div>
      )}
    </div>
  );
}

function Header({
  item,
  postId,
  type,
}: {
  item: CuevanaItem | undefined;
  postId: number;
  type: "movie" | "series";
}) {
  // If we got the item via router state, render fast. Otherwise, the only
  // fallback that doesn't require a new backend route is a search — but
  // we don't know the title; just render a skeleton-ish header. The watch
  // button still works because it uses post_id.
  const title = item?.title ?? `Título #${postId}`;
  const watchHref =
    type === "movie"
      ? `/watch/cuevana/movie/${postId}`
      : `/watch/cuevana/series/${postId}`;
  return (
    <div className="flex flex-col gap-6 md:flex-row md:items-end">
      {item?.poster_url ? (
        <img
          src={item.poster_url}
          alt={title}
          className="w-40 shrink-0 rounded-lg shadow-xl ring-1 ring-bg-3 md:w-56"
        />
      ) : null}
      <div className="flex-1 space-y-3">
        <h1 className="text-2xl font-semibold text-text-1 md:text-4xl">
          {title}{" "}
          <span className="ml-2 align-middle text-xs uppercase tracking-wider text-emerald-300">
            ES
          </span>
        </h1>
        <div className="flex flex-wrap items-center gap-3 text-sm text-text-4">
          {item?.release && <span>{item.release.slice(0, 4)}</span>}
          {typeof item?.rating === "number" && item.rating > 0 && (
            <span className="inline-flex items-center gap-1 text-amber-300">
              <StarIcon className="h-3.5 w-3.5" aria-hidden /> {item.rating.toFixed(1)}
            </span>
          )}
          {item?.genres && item.genres.length > 0 && (
            <span>{item.genres.map((g) => g.name).join(" · ")}</span>
          )}
        </div>
        {type === "movie" && (
          <div className="pt-2">
            <Link
              to={watchHref}
              state={{ cuevanaItem: item }}
              className="inline-flex items-center gap-2 rounded-md bg-accent px-4 py-2 text-sm font-semibold text-white shadow hover:bg-accent-hover"
            >
              <PlayIcon className="h-4 w-4" /> Ver ahora
            </Link>
          </div>
        )}
      </div>
    </div>
  );
}

function EpisodesSection({
  postId,
  item,
}: {
  postId: number;
  item: CuevanaItem | undefined;
}): ReactNode {
  // Two independent episode indexes. cuevana3's is incomplete for some
  // series — "La familia P. Luche" lists 11 episodes there with large gaps
  // (S1: only 3, 6, 9, 28, 32, 35, 38) versus 81 complete on pelisplushd.
  // Rather than guessing which is right, show both counts and let the user
  // choose. The second source is keyed by TITLE (it has its own slugs).
  const [source, setSource] = useState<"cuevana" | "alt">("cuevana");

  const cuevanaQuery = useQuery<CuevanaEpisodesResponse>({
    queryKey: ["cuevana", "episodes", postId],
    queryFn: ({ signal }) => cuevanaEpisodes(postId, signal),
    staleTime: 5 * 60_000,
  });

  // `item` only exists when the user arrived from a list page (router state).
  // On a direct link or hard refresh it is undefined, which would silently
  // disable the alternative source. Recover the series name from any episode
  // slug, which cuevana formats as
  // `/ver-el-episodio/{id}/episodio-{N}-de-{series-name}-temporada-{S}/`.
  const title = useMemo(() => {
    if (item?.title) return item.title;
    for (const season of cuevanaQuery.data?.seasons ?? []) {
      for (const ep of season) {
        const m = /episodio-\d+-de-(.+)-temporada-\d+/i.exec(ep.slug ?? "");
        if (m) return m[1].replace(/-/g, " ").trim();
      }
    }
    return undefined;
  }, [item?.title, cuevanaQuery.data]);

  // Fetched eagerly (not just when selected) so the toggle can advertise the
  // episode count up front — that number is the whole reason to switch.
  const altQuery = useQuery<SecondSourceEpisodesResponse>({
    queryKey: ["second-source", "episodes", title],
    queryFn: ({ signal }) => secondSourceEpisodes(title as string, signal),
    enabled: Boolean(title),
    staleTime: 30 * 60_000,
    retry: false,
  });

  const active = source === "alt" ? altQuery : cuevanaQuery;
  const { isLoading, error, refetch } = active;
  // Both responses expose `seasons: Episode[][]`; the alt one just has more
  // nullable fields, so the grid below renders either without branching.
  const data = active.data as CuevanaEpisodesResponse | undefined;

  const altCount = altQuery.data?.total_episodes ?? 0;
  const cuevanaCount = cuevanaQuery.data?.total_episodes ?? 0;
  const altHasMore = altCount > cuevanaCount;

  // First non-empty season (mirroring TMDB SeriesDetail).
  const firstSeasonNumber = useMemo(() => {
    if (!data) return 1;
    for (const season of data.seasons) {
      if (season.length > 0) return season[0].season_number;
    }
    return 1;
  }, [data]);
  const [selectedSeasonNum, setSelectedSeasonNum] = useState<number | null>(null);

  const sourcePicker =
    altQuery.isSuccess && altCount > 0 ? (
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm text-text-4">Fuente:</span>
        {(
          [
            ["cuevana", "Cuevana", cuevanaCount],
            ["alt", "PelisPlusHD", altCount],
          ] as const
        ).map(([key, label, count]) => (
          <button
            key={key}
            type="button"
            onClick={() => {
              setSource(key);
              // Season numbering differs between sources; reset so we don't
              // land on a season the newly-selected source doesn't have.
              setSelectedSeasonNum(null);
            }}
            className={
              "rounded-md px-3 py-1.5 text-sm font-medium transition " +
              (source === key
                ? "bg-accent text-white"
                : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1")
            }
          >
            {label} ({count})
          </button>
        ))}
        {altHasMore && source === "cuevana" && (
          <span className="text-xs text-text-4">
            PelisPlusHD tiene {altCount - cuevanaCount} episodios más
          </span>
        )}
      </div>
    ) : null;

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data || data.seasons.length === 0) {
    return (
      <div className="space-y-4">
        {sourcePicker}
        <div className="py-8 text-text-4">Sin episodios listados.</div>
      </div>
    );
  }

  const activeSeasonNum = selectedSeasonNum ?? firstSeasonNumber;
  const activeSeason =
    data.seasons.find((s) => s.length > 0 && s[0].season_number === activeSeasonNum) ??
    data.seasons.find((s) => s.length > 0) ??
    [];

  // Season numbers — only seasons with content.
  const seasonNums = data.seasons
    .filter((s) => s.length > 0)
    .map((s) => s[0].season_number);

  return (
    <div className="space-y-4">
      <h2 className="text-xl font-semibold text-text-1">Episodios</h2>
      {sourcePicker}
      <div className="flex flex-wrap gap-2">
        {seasonNums.map((n) => (
          <button
            key={n}
            type="button"
            onClick={() => setSelectedSeasonNum(n)}
            className={
              "rounded-md px-3 py-1.5 text-sm font-medium transition " +
              (n === activeSeasonNum
                ? "bg-accent text-white"
                : "bg-bg-2 text-text-3 hover:bg-bg-3 hover:text-text-1")
            }
          >
            Temporada {n}
          </button>
        ))}
      </div>
      <div className="flex flex-col divide-y divide-bg-3">
        {activeSeason.map((ep) => (
          <EpisodeRow
            key={`${ep.season_number}-${ep.episode_number}`}
            ep={ep}
            postId={postId}
            item={item}
          />
        ))}
      </div>
    </div>
  );
}

function EpisodeRow({
  ep,
  postId,
  item,
}: {
  ep: CuevanaEpisodesResponse["seasons"][number][number];
  postId: number;
  item: CuevanaItem | undefined;
}) {
  // Per-episode URL — cuevana's /episode/{id}/{s}/{e} endpoint returns
  // fresh provider links for exactly this episode.
  const watchHref = `/watch/cuevana/series/${postId}/${ep.season_number}/${ep.episode_number}`;
  const linkState = { cuevanaItem: item };
  return (
    <div className="flex flex-col gap-4 py-5 xl:flex-row xl:items-start xl:gap-6">
      {ep.still_url ? (
        <Link
          to={watchHref}
          state={linkState}
          className="group relative block aspect-video w-full overflow-hidden rounded-lg bg-bg-1 ring-1 ring-bg-3 xl:w-64 xl:shrink-0"
        >
          <img
            src={ep.still_url}
            alt=""
            loading="lazy"
            decoding="async"
            className="h-full w-full object-cover"
          />
          <div className="absolute inset-0 flex items-center justify-center bg-black/40 opacity-0 transition group-hover:opacity-100">
            <PlayIcon className="h-12 w-12 text-white" />
          </div>
        </Link>
      ) : (
        // No still available (the PelisPlusHD index carries S/E + name only).
        // A full aspect-video placeholder here left a huge empty box per row,
        // which read as "broken images". Render a short play tile instead so
        // the row stays compact and obviously clickable.
        <Link
          to={watchHref}
          state={linkState}
          aria-label={`Ver S${ep.season_number}E${ep.episode_number}`}
          className="group flex h-16 w-full items-center justify-center rounded-lg bg-bg-1 ring-1 ring-bg-3 transition hover:bg-bg-2 hover:ring-accent xl:h-20 xl:w-32 xl:shrink-0"
        >
          <PlayIcon className="h-7 w-7 text-text-4 transition group-hover:text-accent" />
        </Link>
      )}
      <div className="flex-1">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h3 className="text-lg font-semibold text-text-1">
            <span className="text-text-4">
              S{ep.season_number}E{ep.episode_number}
            </span>{" "}
            {ep.name || "Sin título"}
          </h3>
          {typeof ep.runtime_minutes === "number" && ep.runtime_minutes > 0 && (
            <span className="text-xs text-text-4">· {ep.runtime_minutes} min</span>
          )}
        </div>
        {ep.overview && (
          <p className="mt-2 max-w-3xl text-sm text-text-3">{ep.overview}</p>
        )}
        <div className="mt-3">
          <Link
            to={watchHref}
            state={linkState}
            className="inline-flex items-center gap-2 rounded-md bg-accent px-3 py-1.5 text-sm font-medium text-white shadow hover:bg-accent-hover"
          >
            <PlayIcon className="h-4 w-4" /> Ver
          </Link>
        </div>
      </div>
    </div>
  );
}
