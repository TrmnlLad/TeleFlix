// Generic horizontal-scroll carousel with prev/next chevrons. Caller provides
// items + renderCard, we own only the scroll mechanics.

import { useRef, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { ChevronLeftIcon, ChevronRightIcon } from "@heroicons/react/24/outline";
import { cn } from "@/lib/cn";

interface RowCarouselProps<T> {
  title: string;
  items: T[] | undefined;
  renderCard: (item: T) => ReactNode;
  keyOf: (item: T) => string | number;
  loading?: boolean;
  loadingSkeleton?: ReactNode;
  error?: unknown;
  errorMessage?: string;
  emptyMessage?: string;
  onSeeAllHref?: string;
}

export function RowCarousel<T>({
  title,
  items,
  renderCard,
  keyOf,
  loading,
  loadingSkeleton,
  error,
  errorMessage = "Couldn't load this row.",
  emptyMessage,
  onSeeAllHref,
}: RowCarouselProps<T>): ReactNode {
  const scrollerRef = useRef<HTMLDivElement | null>(null);

  const scroll = (direction: "prev" | "next"): void => {
    const el = scrollerRef.current;
    if (!el) return;
    const delta = el.clientWidth * 0.85 * (direction === "next" ? 1 : -1);
    el.scrollBy({ left: delta, behavior: "smooth" });
  };

  const isEmpty = !loading && !error && (!items || items.length === 0);
  if (isEmpty && !emptyMessage) return null;

  return (
    <section className="group/row">
      <header className="mb-3 flex items-center justify-between">
        <h2 className="text-lg font-semibold text-text-1">{title}</h2>
        <div className="flex items-center gap-1 opacity-0 transition group-hover/row:opacity-100">
          {onSeeAllHref && (
            <Link
              to={onSeeAllHref}
              className="mr-2 text-xs text-text-3 hover:text-text-1"
            >
              See all →
            </Link>
          )}
          <ChevronButton direction="prev" onClick={() => scroll("prev")} />
          <ChevronButton direction="next" onClick={() => scroll("next")} />
        </div>
      </header>
      {error ? (
        <div className="rounded-lg border border-amber-700/40 bg-amber-900/20 px-4 py-3 text-sm text-amber-300">
          {errorMessage}
        </div>
      ) : isEmpty ? (
        <div className="rounded-lg border border-bg-3 bg-bg-1 px-4 py-3 text-sm text-text-4">
          {emptyMessage}
        </div>
      ) : (
        <div
          ref={scrollerRef}
          className={cn(
            "grid grid-flow-col grid-rows-1 gap-3 overflow-x-auto pb-2",
            "scroll-smooth row-scroller row-mask",
          )}
        >
          {loading ? loadingSkeleton : items?.map((item) => (
            <div key={keyOf(item)}>{renderCard(item)}</div>
          ))}
        </div>
      )}
    </section>
  );
}

function ChevronButton({
  direction,
  onClick,
}: {
  direction: "prev" | "next";
  onClick: () => void;
}): ReactNode {
  const Icon = direction === "next" ? ChevronRightIcon : ChevronLeftIcon;
  return (
    <button
      type="button"
      onClick={onClick}
      aria-label={direction === "next" ? "Scroll right" : "Scroll left"}
      className="hidden rounded-full border border-bg-3 bg-bg-1/80 p-1.5 text-text-3 transition hover:border-bg-3 hover:text-text-1 md:block"
    >
      <Icon className="h-3.5 w-3.5" />
    </button>
  );
}
