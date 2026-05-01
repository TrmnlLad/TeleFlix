import { useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { getMovie, getTv, type TmdbTvDetail } from "@/api/tmdb";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { MovieHero } from "@/features/title/movie-hero";
import { SeasonEpisodes } from "@/features/title/season-episodes";
import { SeasonPicker } from "@/features/title/season-picker";
import { SeriesHero } from "@/features/title/series-hero";

interface Props {
  type: "movie" | "series";
}

export function TitleDetailPage({ type }: Props) {
  const params = useParams<{ tmdbId: string }>();
  const tmdbId = Number(params.tmdbId);

  if (!Number.isFinite(tmdbId)) {
    return <ErrorState error={new Error("Invalid title id")} />;
  }

  if (type === "movie") {
    return <MovieDetail tmdbId={tmdbId} />;
  }
  return <SeriesDetail tmdbId={tmdbId} />;
}

function MovieDetail({ tmdbId }: { tmdbId: number }) {
  const { data, error, isLoading, refetch } = useQuery({
    queryKey: ["tmdb", "movie", tmdbId],
    queryFn: ({ signal }) => getMovie(tmdbId, signal),
  });

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data) return null;

  return <MovieHero movie={data} />;
}

function SeriesDetail({ tmdbId }: { tmdbId: number }) {
  const { data, error, isLoading, refetch } = useQuery<TmdbTvDetail>({
    queryKey: ["tmdb", "tv", tmdbId],
    queryFn: ({ signal }) => getTv(tmdbId, signal),
  });

  const firstSeasonNumber = useMemo(
    () =>
      data?.seasons?.find((s) => s.season_number > 0 && s.episode_count > 0)?.season_number ?? 1,
    [data],
  );
  const [selectedSeason, setSelectedSeason] = useState<number | null>(null);

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data) return null;

  const activeSeason = selectedSeason ?? firstSeasonNumber;
  const releaseYear = data.first_air_date
    ? Number(data.first_air_date.slice(0, 4)) || undefined
    : undefined;

  return (
    <>
      <SeriesHero tv={data} />
      <div id="episodes" className="mx-auto max-w-6xl px-4 pb-12 md:px-6">
        <h2 className="mb-4 mt-2 text-xl font-semibold text-text-1">Episodes</h2>
        {data.seasons && data.seasons.length > 0 ? (
          <>
            <SeasonPicker
              seasons={data.seasons}
              selected={activeSeason}
              onSelect={setSelectedSeason}
            />
            <div className="mt-6">
              <SeasonEpisodes
                tmdbId={tmdbId}
                tvName={data.name}
                seasonNumber={activeSeason}
                releaseYear={releaseYear}
              />
            </div>
          </>
        ) : (
          <div className="py-8 text-text-4">No seasons listed for this title.</div>
        )}
      </div>
    </>
  );
}
