import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { BookmarkIcon, PlayIcon } from "@heroicons/react/24/outline";

import { backdropUrl, searchMovies, searchTv } from "@/api/tmdb";
import { CinematicHero } from "@/components/cinematic-hero";
import { ResultsGrid } from "@/features/discover/results-grid";
import {
  TopRatedMoviesRow,
  TrendingMoviesRow,
  TrendingSeriesRow,
} from "@/features/discover/trending-row";
import { CuevanaTrendingRow } from "@/features/discover/cuevana-rows";
import { FeaturedLiveRow } from "@/features/iptv/featured-live-row";
import { RecentSearches } from "@/features/search/recent-searches";
import { SearchForm } from "@/features/search/search-form";
import { cn } from "@/lib/cn";
import { useFeaturedPicks, type FeaturedPick } from "@/lib/featured-pick";

const ROTATION_MS = 6000;
const ROTATION_COUNT = 5;

export function HomePage() {
  const [searchParams] = useSearchParams();
  const query = (searchParams.get("q") ?? "").trim();
  const featured = useFeaturedPicks(ROTATION_COUNT);

  const movies = useQuery({
    queryKey: ["search", "movie", query],
    queryFn: ({ signal }) => searchMovies(query, undefined, signal),
    enabled: query.length > 0,
  });
  const tv = useQuery({
    queryKey: ["search", "tv", query],
    queryFn: ({ signal }) => searchTv(query, undefined, signal),
    enabled: query.length > 0,
  });

  const isSearching = query.length > 0;
  const loading = isSearching && (movies.isLoading || tv.isLoading);
  const results = isSearching
    ? [
        ...(movies.data?.results ?? []).map((d) => ({ type: "movie" as const, data: d })),
        ...(tv.data?.results ?? []).map((d) => ({ type: "series" as const, data: d })),
      ].sort((a, b) => (b.data.popularity ?? 0) - (a.data.popularity ?? 0))
    : [];

  return (
    <>
      {!isSearching && featured.data.length > 0 && (
        <FeaturedHeroCarousel items={featured.data} />
      )}
      <div className="mx-auto max-w-7xl safe-px-4 md:safe-px-6">
        {isSearching ? (
          <div className="space-y-6 py-8">
            <SearchForm initialQuery={query} />
            <RecentSearches />
            <ResultsGrid
              results={results}
              loading={loading}
              emptyMessage={`No results for "${query}".`}
            />
          </div>
        ) : (
          <div className="space-y-8 py-8">
            <SearchForm initialQuery="" />
            <FeaturedLiveRow onSeeAllHref="/live" />
            <TrendingMoviesRow />
            <TrendingSeriesRow />
            <CuevanaTrendingRow />
            <TopRatedMoviesRow />
          </div>
        )}
      </div>
    </>
  );
}

function FeaturedHeroCarousel({ items }: { items: FeaturedPick[] }) {
  const [index, setIndex] = useState(0);
  const [paused, setPaused] = useState(false);

  // Auto-advance. Pauses while the user hovers (desktop) so they can read.
  useEffect(() => {
    if (paused || items.length <= 1) return;
    const id = setInterval(() => {
      setIndex((i) => (i + 1) % items.length);
    }, ROTATION_MS);
    return () => clearInterval(id);
  }, [items.length, paused]);

  // Reset to first slide if the items list shrinks or refetches.
  useEffect(() => {
    if (index >= items.length) setIndex(0);
  }, [items.length, index]);

  return (
    <div
      // Sizing strategy:
      //   • Portrait phone (<sm): ~70vh, capped 320-560px so the hero
      //     fills the viewport meaningfully without scrolling past it.
      //   • Landscape phone (sm-lg): cap at the actual viewport so the
      //     hero is one screenful instead of forcing a 520px-tall block
      //     into a 430px-tall landscape window (the reported bug).
      //   • Desktop / TV (lg+): the original 75vh / 520-860 box.
      // Using min/max-h with vh keeps the visual weight consistent
      // across orientations on the same device.
      className="relative h-[70vh] min-h-[320px] max-h-[560px] sm:h-[80vh] sm:max-h-[80vh] lg:h-[75vh] lg:min-h-[520px] lg:max-h-[860px]"
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
    >
      {items.map((item, i) => (
        <div
          key={item.tmdbId}
          aria-hidden={i !== index}
          className={cn(
            "absolute inset-0 transition-opacity duration-1000 ease-out",
            i === index
              ? "z-10 opacity-100"
              : "pointer-events-none z-0 opacity-0",
          )}
        >
          <CinematicHero
            fillParent
            eyebrow="Featured Today"
            title={item.title}
            description={item.overview}
            backdropUrl={backdropUrl(item.backdropPath, "original")}
            primaryCta={{
              label: "Watch Now",
              to: `/title/movie/${item.tmdbId}`,
              icon: <PlayIcon className="h-4 w-4" />,
            }}
            secondaryCta={{
              label: "More Info",
              to: `/title/movie/${item.tmdbId}`,
              icon: <BookmarkIcon className="h-4 w-4" />,
            }}
          />
        </div>
      ))}
      {items.length > 1 && (
        <div className="pointer-events-none absolute inset-x-0 bottom-4 z-20 flex justify-center gap-2">
          {items.map((item, i) => (
            <button
              key={item.tmdbId}
              type="button"
              aria-label={`Show featured slide ${i + 1}`}
              onClick={() => setIndex(i)}
              className={cn(
                "pointer-events-auto h-1.5 rounded-full transition-all",
                i === index ? "w-8 bg-accent" : "w-4 bg-white/30 hover:bg-white/60",
              )}
            />
          ))}
        </div>
      )}
    </div>
  );
}
