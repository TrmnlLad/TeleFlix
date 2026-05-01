import { backdropUrl, type TmdbTvDetail } from "@/api/tmdb";
import { CinematicHero } from "@/components/cinematic-hero";

interface Props {
  tv: TmdbTvDetail;
}

export function SeriesHero({ tv }: Props) {
  const startYear = tv.first_air_date?.slice(0, 4);
  const seasonCount = tv.seasons?.filter(
    (s) => s.season_number > 0 && s.episode_count > 0,
  ).length;
  const parts = ["Series"];
  if (startYear) parts.push(startYear);
  if (seasonCount) parts.push(`${seasonCount} season${seasonCount === 1 ? "" : "s"}`);
  return (
    <CinematicHero
      eyebrow={parts.join(" · ")}
      title={tv.name}
      description={tv.overview ?? undefined}
      backdropUrl={backdropUrl(tv.backdrop_path, "w1280")}
      primaryCta={{
        label: "Browse Episodes",
        to: "#episodes",
      }}
      variant="compact"
    />
  );
}
