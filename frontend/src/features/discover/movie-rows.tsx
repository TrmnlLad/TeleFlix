// Movie-only rows used by /movies. Trending Movies + Top Rated lives in
// trending-row.tsx (shared with home).

import { useQuery } from "@tanstack/react-query";

import {
  getNowPlayingMovies,
  getPopularMovies,
  getUpcomingMovies,
  type TmdbMovieResult,
  type TmdbPaginatedResults,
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

interface MovieRowProps {
  title: string;
  queryKey: readonly unknown[];
  fetcher: (signal?: AbortSignal) => Promise<TmdbPaginatedResults<TmdbMovieResult>>;
  staleTime?: number;
}

function MovieRow({ title, queryKey, fetcher, staleTime = 30 * 60_000 }: MovieRowProps) {
  const { data, isLoading, error } = useQuery<TmdbPaginatedResults<TmdbMovieResult>>({
    queryKey,
    queryFn: ({ signal }) => fetcher(signal),
    staleTime,
  });
  return (
    <RowCarousel<TmdbMovieResult>
      title={title}
      items={data?.results.slice(0, ROW_LIMIT)}
      keyOf={(m) => m.id}
      loading={isLoading}
      loadingSkeleton={loadingSkeleton()}
      error={error}
      renderCard={(m) => (
        <TitleCard
          tmdbId={m.id}
          type="movie"
          title={m.title ?? "Untitled"}
          posterPath={m.poster_path}
          rating={m.vote_average}
        />
      )}
    />
  );
}

export function PopularMoviesRow() {
  return (
    <MovieRow
      title="Popular Movies"
      queryKey={["tmdb", "popular", "movie"]}
      fetcher={getPopularMovies}
    />
  );
}

export function NowPlayingMoviesRow() {
  return (
    <MovieRow
      title="Now Playing in Theaters"
      queryKey={["tmdb", "now-playing", "movie"]}
      fetcher={getNowPlayingMovies}
    />
  );
}

export function UpcomingMoviesRow() {
  return (
    <MovieRow
      title="Coming Soon"
      queryKey={["tmdb", "upcoming", "movie"]}
      fetcher={getUpcomingMovies}
    />
  );
}
