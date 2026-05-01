import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";

import {
  getTopRatedMovies,
  getTrendingMovies,
  getTrendingTv,
  type TmdbMovieResult,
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

type RankedMovie = { movie: TmdbMovieResult; topBadge: "TOP" | null };

export function TrendingMoviesRow() {
  const { data, isLoading, error } = useQuery<TmdbPaginatedResults<TmdbMovieResult>>({
    queryKey: ["tmdb", "trending", "movie", "week"],
    queryFn: ({ signal }) => getTrendingMovies("week", signal),
    staleTime: 10 * 60_000,
  });
  const ranked = useMemo<RankedMovie[]>(() => {
    const slice = data?.results.slice(0, ROW_LIMIT) ?? [];
    return slice.map((movie, i) => ({ movie, topBadge: i < 3 ? "TOP" : null }));
  }, [data]);
  return (
    <RowCarousel<RankedMovie>
      title="Trending Today"
      items={data ? ranked : undefined}
      keyOf={(r) => r.movie.id}
      loading={isLoading}
      loadingSkeleton={loadingSkeleton()}
      error={error}
      renderCard={(r) => (
        <TitleCard
          tmdbId={r.movie.id}
          type="movie"
          title={r.movie.title ?? "Untitled"}
          posterPath={r.movie.poster_path}
          topBadge={r.topBadge}
          qualityBadge="HD"
          rating={r.movie.vote_average}
        />
      )}
    />
  );
}

export function TrendingSeriesRow() {
  const { data, isLoading, error } = useQuery<TmdbPaginatedResults<TmdbTvResult>>({
    queryKey: ["tmdb", "trending", "tv", "week"],
    queryFn: ({ signal }) => getTrendingTv("week", signal),
    staleTime: 10 * 60_000,
  });
  return (
    <RowCarousel<TmdbTvResult>
      title="Trending Series"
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

export function TopRatedMoviesRow() {
  const { data, isLoading, error } = useQuery<TmdbPaginatedResults<TmdbMovieResult>>({
    queryKey: ["tmdb", "top-rated", "movie"],
    queryFn: ({ signal }) => getTopRatedMovies(signal),
    staleTime: 60 * 60_000,
  });
  return (
    <RowCarousel<TmdbMovieResult>
      title="Top Rated Movies"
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
