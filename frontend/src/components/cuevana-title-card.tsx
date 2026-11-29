// Variant of <TitleCard> for cuevana items. Different from TMDB-driven
// TitleCard because (a) the link target is /cuevana/{type}/{post_id}
// (not /title/movie/{tmdbId}) and (b) cuevana already supplies a full
// poster URL — we don't need posterUrl(path,size) stitching.

import { Link } from "react-router-dom";
import { StarIcon } from "@heroicons/react/24/solid";

import { cn } from "@/lib/cn";
import type { CuevanaItem } from "@/api/cuevana";

interface Props {
  item: CuevanaItem;
}

export function CuevanaTitleCard({ item }: Props) {
  const href =
    item.type === "movie"
      ? `/cuevana/movie/${item.post_id}`
      : `/cuevana/series/${item.post_id}`;
  return (
    <Link
      to={href}
      state={{ cuevanaItem: item }}
      className={cn(
        "group relative block w-32 shrink-0 overflow-hidden rounded-lg sm:w-36 md:w-40",
        "card-zoom",
      )}
      data-testid="cuevana-title-card"
    >
      <div className="relative aspect-[2/3] w-full overflow-hidden rounded-lg bg-bg-1">
        {item.poster_url ? (
          <img
            src={item.poster_url}
            alt={item.title}
            loading="lazy"
            decoding="async"
            className="h-full w-full object-cover"
          />
        ) : (
          <div className="flex h-full w-full items-center justify-center text-xs text-text-4">
            (sin póster)
          </div>
        )}
        <div className="absolute right-1.5 top-1.5 rounded bg-black/70 px-1.5 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-emerald-300 ring-1 ring-emerald-400/40">
          ES
        </div>
      </div>
      <div className="mt-2 px-0.5">
        <h3 className="truncate text-sm font-medium text-text-1">{item.title}</h3>
        <div className="mt-0.5 flex items-center gap-2 text-xs text-text-4">
          {item.release && <span>{item.release.slice(0, 4)}</span>}
          {typeof item.rating === "number" && item.rating > 0 && (
            <span className="inline-flex items-center gap-0.5">
              <StarIcon className="h-3 w-3 text-amber-400" aria-hidden />
              {item.rating.toFixed(1)}
            </span>
          )}
        </div>
      </div>
    </Link>
  );
}
