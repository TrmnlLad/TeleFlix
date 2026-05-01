import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import { searchTv } from "@/api/tmdb";
import { ResultsGrid } from "@/features/discover/results-grid";
import { TrendingSeriesRow } from "@/features/discover/trending-row";
import {
  AiringTodayTvRow,
  OnTheAirTvRow,
  PopularTvRow,
  TopRatedTvRow,
} from "@/features/discover/tv-rows";
import { RecentSearches } from "@/features/search/recent-searches";
import { SearchForm } from "@/features/search/search-form";

export function TvPage() {
  const [searchParams] = useSearchParams();
  const query = (searchParams.get("q") ?? "").trim();
  const isSearching = query.length > 0;

  const tv = useQuery({
    queryKey: ["search", "tv", query],
    queryFn: ({ signal }) => searchTv(query, undefined, signal),
    enabled: isSearching,
  });

  const results = isSearching
    ? (tv.data?.results ?? [])
        .map((d) => ({ type: "series" as const, data: d }))
        .sort((a, b) => (b.data.popularity ?? 0) - (a.data.popularity ?? 0))
    : [];

  return (
    <div className="mx-auto max-w-7xl px-4 md:px-6">
      {isSearching ? (
        <div className="space-y-6 py-8">
          <SearchForm
            initialQuery={query}
            placeholder="Search TV Shows…"
            submitTo="/tv"
          />
          <RecentSearches />
          <ResultsGrid
            results={results}
            loading={tv.isLoading}
            emptyMessage={`No TV shows match "${query}".`}
          />
        </div>
      ) : (
        <div className="space-y-8 py-8">
          <SearchForm placeholder="Search TV Shows…" submitTo="/tv" />
          <TrendingSeriesRow />
          <PopularTvRow />
          <TopRatedTvRow />
          <OnTheAirTvRow />
          <AiringTodayTvRow />
        </div>
      )}
    </div>
  );
}
