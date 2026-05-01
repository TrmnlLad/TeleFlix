// Ported from Seerr (MIT) — src/components/TvDetails/Season/index.tsx.
// Data source switched from Seerr's `/api/v1/tv/{id}/season/{n}` to TMDB direct via TanStack Query.
// CachedImage replaced with plain <img>; react-intl removed; "Watch" CTA added per episode.
// See NOTICES.md.

import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { PlayIcon } from "@heroicons/react/24/solid";
import { getSeason, stillUrl } from "@/api/tmdb";
import { LoadingSpinner } from "@/components/loading-spinner";
import { ErrorState } from "@/components/error-state";

interface Props {
  tmdbId: number;
  tvName: string;
  seasonNumber: number;
  releaseYear?: number;
}

export function SeasonEpisodes({ tmdbId, tvName, seasonNumber, releaseYear }: Props) {
  const { data, error, isLoading, refetch } = useQuery({
    queryKey: ["tmdb", "season", tmdbId, seasonNumber],
    queryFn: ({ signal }) => getSeason(tmdbId, seasonNumber, signal),
    staleTime: 5 * 60_000,
  });

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data) return null;

  if (!data.episodes || data.episodes.length === 0) {
    return <div className="py-8 text-center text-text-4">Episode list unavailable.</div>;
  }

  return (
    <div className="flex flex-col divide-y divide-bg-3">
      {data.episodes.map((ep) => {
        const still = stillUrl(ep.still_path, "w300");
        const watchHref = `/watch/tv/${tmdbId}/${seasonNumber}/${ep.episode_number}`;
        return (
          <div
            key={ep.id}
            className="flex flex-col gap-4 py-5 xl:flex-row xl:items-start xl:gap-6"
          >
            {still ? (
              <Link
                to={watchHref}
                state={{ title: tvName, year: releaseYear }}
                className="group relative block aspect-video w-full overflow-hidden rounded-lg bg-bg-1 ring-1 ring-bg-3 xl:w-64 xl:shrink-0"
              >
                <img
                  src={still}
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
              <div className="aspect-video w-full rounded-lg bg-bg-1 ring-1 ring-bg-3 xl:w-64 xl:shrink-0" />
            )}

            <div className="flex-1">
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <h3 className="text-lg font-semibold text-text-1">
                  <span className="text-text-4">E{ep.episode_number}</span>{" "}
                  {ep.name || "Untitled"}
                </h3>
                {ep.air_date && (
                  <span className="text-xs uppercase tracking-wider text-text-4">
                    {ep.air_date}
                  </span>
                )}
                {typeof ep.runtime === "number" && ep.runtime > 0 && (
                  <span className="text-xs text-text-4">· {ep.runtime} min</span>
                )}
              </div>
              {ep.overview && (
                <p className="mt-2 max-w-3xl text-sm text-text-3">{ep.overview}</p>
              )}
              <div className="mt-3">
                <Link
                  to={watchHref}
                  state={{ title: tvName, year: releaseYear }}
                  className="inline-flex items-center gap-2 rounded-md bg-accent px-3 py-1.5 text-sm font-medium text-white shadow hover:bg-accent-hover"
                >
                  <PlayIcon className="h-4 w-4" /> Watch
                </Link>
              </div>
            </div>
          </div>
        );
      })}
    </div>
  );
}
