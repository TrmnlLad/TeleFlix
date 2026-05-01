import { PlayIcon } from "@heroicons/react/24/solid";

import { backdropUrl, type TmdbMovieDetail } from "@/api/tmdb";
import { CinematicHero } from "@/components/cinematic-hero";

interface Props {
  movie: TmdbMovieDetail;
}

export function MovieHero({ movie }: Props) {
  const year = movie.release_date?.slice(0, 4);
  const eyebrow = year ? `Movie · ${year}` : "Movie";
  return (
    <CinematicHero
      eyebrow={eyebrow}
      title={movie.title}
      description={movie.overview ?? undefined}
      backdropUrl={backdropUrl(movie.backdrop_path, "w1280")}
      primaryCta={{
        label: "Watch Now",
        to: `/watch/movie/${movie.id}`,
        icon: <PlayIcon className="h-4 w-4" />,
      }}
      variant="compact"
    />
  );
}
