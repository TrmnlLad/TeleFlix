import { Link } from "react-router-dom";
import { StarIcon } from "@heroicons/react/24/solid";

import { posterUrl } from "@/api/tmdb";
import { cn } from "@/lib/cn";

import { QualityBadge } from "./quality-badge";
import { TopBadge } from "./top-badge";

interface TitleCardProps {
  tmdbId: number;
  type: "movie" | "series";
  title: string;
  posterPath: string | null | undefined;
  topBadge?: "TOP" | "TRENDING" | "NEW" | null;
  qualityBadge?: "1080p" | "4K" | "HD" | null;
  rating?: number;
}

export function TitleCard({
  tmdbId,
  type,
  title,
  posterPath,
  topBadge,
  qualityBadge,
  rating,
}: TitleCardProps) {
  const href = type === "movie" ? `/title/movie/${tmdbId}` : `/title/tv/${tmdbId}`;
  const poster = posterUrl(posterPath, "w500");
  return (
    <Link
      to={href}
      className={cn(
        "group relative block w-32 shrink-0 overflow-hidden rounded-lg sm:w-36 md:w-40",
        "card-zoom",
      )}
      data-testid="title-card"
    >
      <div className="relative aspect-[2/3] w-full overflow-hidden rounded-lg bg-bg-1">
        {poster ? (
          <img
            src={poster}
            alt=""
            loading="lazy"
            decoding="async"
            className="absolute inset-0 h-full w-full object-cover"
          />
        ) : (
          <div className="absolute inset-0 flex items-center justify-center px-3 text-center text-xs text-text-4">
            {title}
          </div>
        )}
        {topBadge && <TopBadge label={topBadge} className="absolute left-2 top-2" />}
        {qualityBadge && <QualityBadge label={qualityBadge} className="absolute right-2 top-2" />}
        <div
          className={cn(
            "absolute inset-x-0 bottom-0 flex flex-col gap-1 p-2",
            "bg-gradient-to-t from-black/90 via-black/40 to-transparent",
            "opacity-0 transition group-hover:opacity-100",
          )}
        >
          {typeof rating === "number" && rating > 0 && (
            <div className="flex items-center gap-1 text-[11px] text-text-2">
              <StarIcon className="h-3 w-3 text-accent" />
              {rating.toFixed(1)}
            </div>
          )}
          <h3 className="line-clamp-2 text-sm font-semibold text-text-1">{title}</h3>
        </div>
      </div>
    </Link>
  );
}
