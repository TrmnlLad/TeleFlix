import { useQuery } from "@tanstack/react-query";

import {
  getTrendingMovies,
  type TmdbMovieResult,
  type TmdbPaginatedResults,
} from "@/api/tmdb";

export interface FeaturedPick {
  tmdbId: number;
  type: "movie";
  title: string;
  backdropPath: string | null;
  overview: string;
}

function toPick(m: TmdbMovieResult): FeaturedPick {
  return {
    tmdbId: m.id,
    type: "movie",
    title: m.title ?? "Untitled",
    backdropPath: m.backdrop_path ?? null,
    overview: m.overview ?? "",
  };
}

/** Top N week-trending movies for the home hero carousel. Reuses the same
 * queryKey as `<TrendingMoviesRow>` so the carousel costs zero extra HTTP. */
export function useFeaturedPicks(
  count = 5,
): { data: FeaturedPick[]; isLoading: boolean } {
  const q = useQuery<TmdbPaginatedResults<TmdbMovieResult>>({
    queryKey: ["tmdb", "trending", "movie", "week"],
    queryFn: ({ signal }) => getTrendingMovies("week", signal),
    staleTime: 10 * 60_000,
  });
  // Filter out items missing a backdrop — the hero is image-led; an empty
  // bg-bg-1 fallback breaks the rotation feel.
  const picks = (q.data?.results ?? [])
    .filter((m) => !!m.backdrop_path)
    .slice(0, count)
    .map(toPick);
  return { data: picks, isLoading: q.isLoading };
}

export function useFeaturedPick(): { data: FeaturedPick | null; isLoading: boolean } {
  const { data, isLoading } = useFeaturedPicks(1);
  return { data: data[0] ?? null, isLoading };
}
