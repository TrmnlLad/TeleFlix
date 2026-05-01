// TV-only rows used by /tv. Trending Series lives in trending-row.tsx (shared
// with home).

import { useQuery } from "@tanstack/react-query";

import {
  getAiringTodayTv,
  getOnTheAirTv,
  getPopularTv,
  getTopRatedTv,
  type TmdbPaginatedResults,
  type TmdbTvResult,
} from "@/api/tmdb";
import { RowCarousel } from "@/components/row-carousel";
import { TitleCard } from "@/components/title-card";
import { TitleCardSkeleton } from "@/components/title-card-skeleton";

const ROW_LIMIT = 16;
const SKELETON_COUNT = 8;

function loadingSkeleton() {
  return (
    <>
      {Array.from({ length: SKELETON_COUNT }).map((_, i) => (
        <TitleCardSkeleton key={i} />
      ))}
    </>
  );
}

interface TvRowProps {
  title: string;
  queryKey: readonly unknown[];
  fetcher: (signal?: AbortSignal) => Promise<TmdbPaginatedResults<TmdbTvResult>>;
  staleTime?: number;
}

function TvRow({ title, queryKey, fetcher, staleTime = 30 * 60_000 }: TvRowProps) {
  const { data, isLoading, error } = useQuery<TmdbPaginatedResults<TmdbTvResult>>({
    queryKey,
    queryFn: ({ signal }) => fetcher(signal),
    staleTime,
  });
  return (
    <RowCarousel<TmdbTvResult>
      title={title}
      items={data?.results.slice(0, ROW_LIMIT)}
      keyOf={(s) => s.id}
      loading={isLoading}
      loadingSkeleton={loadingSkeleton()}
      error={error}
      renderCard={(s) => (
        <TitleCard
          tmdbId={s.id}
          type="series"
          title={s.name ?? "Untitled"}
          posterPath={s.poster_path}
          rating={s.vote_average}
        />
      )}
    />
  );
}

export function PopularTvRow() {
  return (
    <TvRow
      title="Popular TV Shows"
      queryKey={["tmdb", "popular", "tv"]}
      fetcher={getPopularTv}
    />
  );
}

export function TopRatedTvRow() {
  return (
    <TvRow
      title="Top Rated TV Shows"
      queryKey={["tmdb", "top-rated", "tv"]}
      fetcher={getTopRatedTv}
    />
  );
}

export function OnTheAirTvRow() {
  return (
    <TvRow
      title="On The Air"
      queryKey={["tmdb", "on-the-air", "tv"]}
      fetcher={getOnTheAirTv}
    />
  );
}

export function AiringTodayTvRow() {
  return (
    <TvRow
      title="Airing Today"
      queryKey={["tmdb", "airing-today", "tv"]}
      fetcher={getAiringTodayTv}
    />
  );
}
