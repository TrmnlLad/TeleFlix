import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { searchMovies } from "@/api/tmdb";
import { ResultsGrid } from "@/features/discover/results-grid";
import {
  NowPlayingMoviesRow,
  PopularMoviesRow,
  UpcomingMoviesRow,
} from "@/features/discover/movie-rows";
import {
  TopRatedMoviesRow,
  TrendingMoviesRow,
} from "@/features/discover/trending-row";
import { RecentSearches } from "@/features/search/recent-searches";
import { SearchForm } from "@/features/search/search-form";

export function MoviesPage() {
  const [searchParams] = useSearchParams();
  const query = (searchParams.get("q") ?? "").trim();
  const isSearching = query.length > 0;

  const movies = useQuery({
    queryKey: ["search", "movie", query],
    queryFn: ({ signal }) => searchMovies(query, undefined, signal),
    enabled: isSearching,
  });

  const results = isSearching
    ? (movies.data?.results ?? [])
        .map((d) => ({ type: "movie" as const, data: d }))
        .sort((a, b) => (b.data.popularity ?? 0) - (a.data.popularity ?? 0))
    : [];

  return (
    <div className="mx-auto max-w-7xl px-4 md:px-6">
      {isSearching ? (
        <div className="space-y-6 py-8">
          <SearchForm
            initialQuery={query}
            placeholder="Search a movie…"
            submitTo="/movies"
          />
          <RecentSearches />
          <ResultsGrid
            results={results}
            loading={movies.isLoading}
            emptyMessage={`No movies match "${query}".`}
          />
        </div>
      ) : (
        <div className="space-y-8 py-8">
          <SearchForm placeholder="Search a movie…" submitTo="/movies" />
          <TrendingMoviesRow />
          <PopularMoviesRow />
          <TopRatedMoviesRow />
          <NowPlayingMoviesRow />
          <UpcomingMoviesRow />
        </div>
      )}
    </div>
  );
}
