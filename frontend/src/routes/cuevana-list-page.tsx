// Películas / Series in Spanish — catalog browse + search. One component
// driven by a `type` prop, mirroring how MoviesPage / TvPage stay DRY.

import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";

import {
  cuevanaMovies,
  cuevanaSearch,
  cuevanaSeries,
  type CuevanaItem,
  type CuevanaListResponse,
  type CuevanaSearchResponse,
} from "@/api/cuevana";
import { CuevanaTitleCard } from "@/components/cuevana-title-card";
import { ErrorState } from "@/components/error-state";
import { LoadingSpinner } from "@/components/loading-spinner";
import { SearchForm } from "@/features/search/search-form";

interface Props {
  type: "movie" | "series";
}

export function CuevanaListPage({ type }: Props) {
  const [searchParams] = useSearchParams();
  const query = (searchParams.get("q") ?? "").trim();
  const isSearching = query.length > 0;

  const heading = type === "movie" ? "Películas" : "Series";
  const headingSubtitle =
    type === "movie"
      ? "Películas en español — descubrimiento desde cuevana3."
      : "Series en español — descubrimiento desde cuevana3.";

  return (
    <div className="mx-auto max-w-7xl space-y-6 py-8 safe-px-4 md:safe-px-6">
      <div>
        <h1 className="text-2xl font-semibold text-text-1 md:text-3xl">
          {heading}{" "}
          <span className="ml-2 align-middle text-xs uppercase tracking-wider text-emerald-300">
            ES
          </span>
        </h1>
        <p className="mt-1 text-sm text-text-3">{headingSubtitle}</p>
      </div>
      <SearchForm initialQuery={query} />
      {isSearching ? (
        <SearchResults query={query} typeFilter={type} />
      ) : (
        <Catalog type={type} />
      )}
    </div>
  );
}

function Catalog({ type }: { type: "movie" | "series" }) {
  const [page, setPage] = useState(1);
  // Reset to page 1 when the user changes catalog type (covered by mount,
  // but explicit useEffect for clarity if user toggles via nav).
  useEffect(() => {
    setPage(1);
  }, [type]);

  const fetcher = type === "movie" ? cuevanaMovies : cuevanaSeries;
  const { data, isLoading, error, refetch } = useQuery<CuevanaListResponse>({
    queryKey: ["cuevana", type === "movie" ? "movies" : "series", page],
    queryFn: ({ signal }) => fetcher(page, signal),
    staleTime: 5 * 60_000,
  });

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data) return null;

  return (
    <div className="space-y-6">
      <Grid items={data.items} />
      <Pagination
        page={page}
        totalPages={data.total_pages}
        onChange={setPage}
        totalItems={data.total_items}
      />
    </div>
  );
}

function SearchResults({
  query,
  typeFilter,
}: {
  query: string;
  typeFilter: "movie" | "series";
}) {
  const { data, isLoading, error, refetch } = useQuery<CuevanaSearchResponse>({
    queryKey: ["cuevana", "search", query],
    queryFn: ({ signal }) => cuevanaSearch(query, signal),
  });

  if (isLoading) return <LoadingSpinner />;
  if (error) return <ErrorState error={error} onRetry={() => refetch()} />;
  if (!data) return null;
  const items = data.items.filter((i) => i.type === typeFilter);
  if (items.length === 0) {
    return (
      <div className="py-12 text-center text-text-4">
        Sin resultados para "{query}".
      </div>
    );
  }
  return <Grid items={items} />;
}

function Grid({ items }: { items: CuevanaItem[] }) {
  if (items.length === 0) {
    return <div className="py-12 text-center text-text-4">Nada por aquí.</div>;
  }
  return (
    <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 xl:grid-cols-6">
      {items.map((it) => (
        <CuevanaTitleCard key={it.post_id} item={it} />
      ))}
    </div>
  );
}

function Pagination({
  page,
  totalPages,
  totalItems,
  onChange,
}: {
  page: number;
  totalPages: number;
  totalItems: number;
  onChange: (p: number) => void;
}) {
  if (totalPages <= 1) return null;
  return (
    <div className="flex items-center justify-between gap-4 pt-2">
      <button
        type="button"
        onClick={() => onChange(Math.max(1, page - 1))}
        disabled={page <= 1}
        className="rounded-md bg-bg-2 px-3 py-1.5 text-sm text-text-2 hover:bg-bg-3 disabled:opacity-40"
      >
        ← Anterior
      </button>
      <div className="text-xs text-text-4">
        Página {page} de {totalPages} · {totalItems.toLocaleString()} títulos
      </div>
      <button
        type="button"
        onClick={() => onChange(Math.min(totalPages, page + 1))}
        disabled={page >= totalPages}
        className="rounded-md bg-bg-2 px-3 py-1.5 text-sm text-text-2 hover:bg-bg-3 disabled:opacity-40"
      >
        Siguiente →
      </button>
    </div>
  );
}
