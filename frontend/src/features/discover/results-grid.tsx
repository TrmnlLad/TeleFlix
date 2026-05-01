import { TitleCard } from "@/components/title-card";
import { TitleCardSkeleton } from "@/components/title-card-skeleton";
import type { TmdbMovieResult, TmdbTvResult } from "@/api/tmdb";

interface SearchResult {
  type: "movie" | "series";
  data: TmdbMovieResult | TmdbTvResult;
}

interface Props {
  results: SearchResult[];
  loading?: boolean;
  emptyMessage?: string;
}

const SKELETON_COUNT = 12;

export function ResultsGrid({ results, loading, emptyMessage }: Props) {
  if (loading) {
    return (
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 xl:grid-cols-8">
        {Array.from({ length: SKELETON_COUNT }).map((_, i) => (
          <TitleCardSkeleton key={i} />
        ))}
      </div>
    );
  }

  if (results.length === 0) {
    return (
      <div className="py-16 text-center text-text-4">
        {emptyMessage ?? "No results."}
      </div>
    );
  }

  return (
    <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-6 xl:grid-cols-8">
      {results.map(({ type, data }) => {
        const title =
          type === "movie"
            ? (data as TmdbMovieResult).title
            : (data as TmdbTvResult).name;
        return (
          <TitleCard
            key={`${type}-${data.id}`}
            tmdbId={data.id}
            type={type}
            title={title ?? "Untitled"}
            posterPath={data.poster_path}
          />
        );
      })}
    </div>
  );
}
