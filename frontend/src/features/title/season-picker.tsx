import { cn } from "@/lib/cn";
import type { TmdbSeason } from "@/api/tmdb";

interface Props {
  seasons: TmdbSeason[];
  selected: number;
  onSelect: (seasonNumber: number) => void;
}

export function SeasonPicker({ seasons, selected, onSelect }: Props) {
  // Hide season 0 (specials) and empty seasons.
  const visible = seasons.filter((s) => s.season_number > 0 && s.episode_count > 0);
  if (visible.length === 0) return null;

  return (
    <div className="flex flex-wrap gap-2" role="tablist" aria-label="Seasons">
      {visible.map((s) => {
        const isSelected = s.season_number === selected;
        return (
          <button
            key={s.id}
            role="tab"
            aria-selected={isSelected}
            onClick={() => onSelect(s.season_number)}
            className={cn(
              "rounded-full border px-3 py-1.5 text-sm font-medium transition",
              isSelected
                ? "border-accent bg-accent text-white"
                : "border-bg-3 bg-bg-1 text-text-2 hover:border-accent hover:text-text-1",
            )}
          >
            <span>Season {s.season_number}</span>
            <span className="ml-1.5 text-xs opacity-70">
              · {s.episode_count} ep{s.episode_count === 1 ? "" : "s"}
            </span>
          </button>
        );
      })}
    </div>
  );
}
