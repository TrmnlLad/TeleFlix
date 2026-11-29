// Cuevana discovery rows for the Home page. Mirrors the shape of
// trending-row.tsx (TMDB) but data comes from the backend's /cuevana
// proxy instead of TMDB directly.

import { useQuery } from "@tanstack/react-query";

import { cuevanaTrending, type CuevanaListResponse } from "@/api/cuevana";
import { CuevanaTitleCard } from "@/components/cuevana-title-card";
import { RowCarousel } from "@/components/row-carousel";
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

export function CuevanaTrendingRow() {
  const { data, isLoading, error } = useQuery<CuevanaListResponse>({
    queryKey: ["cuevana", "trending", 1],
    queryFn: ({ signal }) => cuevanaTrending(1, signal),
    staleTime: 10 * 60_000,
  });
  const items = data?.items.slice(0, ROW_LIMIT);
  return (
    <RowCarousel
      title="Tendencias en Español"
      items={items}
      keyOf={(i) => i.post_id}
      loading={isLoading}
      loadingSkeleton={loadingSkeleton()}
      error={error}
      onSeeAllHref="/peliculas"
      renderCard={(i) => <CuevanaTitleCard item={i} />}
    />
  );
}
