// Narrow TS types for TMDB responses — only the fields we render.

export type MediaType = "movie" | "tv" | "person";

export interface TmdbMovieResult {
  id: number;
  title: string;
  original_title?: string;
  release_date?: string;
  overview?: string;
  poster_path: string | null;
  backdrop_path: string | null;
  vote_average?: number;
  popularity?: number;
}

export interface TmdbTvResult {
  id: number;
  name: string;
  original_name?: string;
  first_air_date?: string;
  overview?: string;
  poster_path: string | null;
  backdrop_path: string | null;
  vote_average?: number;
  popularity?: number;
}

export interface TmdbMovieDetail extends TmdbMovieResult {
  runtime?: number;
  genres?: { id: number; name: string }[];
  tagline?: string;
  status?: string;
}

export interface TmdbTvDetail extends TmdbTvResult {
  number_of_seasons?: number;
  number_of_episodes?: number;
  genres?: { id: number; name: string }[];
  tagline?: string;
  status?: string;
  seasons?: TmdbSeason[];
}

export interface TmdbSeason {
  id: number;
  season_number: number;
  episode_count: number;
  name: string;
  overview?: string;
  air_date?: string;
  poster_path: string | null;
}

export interface TmdbEpisode {
  id: number;
  episode_number: number;
  season_number: number;
  name: string;
  overview?: string;
  still_path: string | null;
  air_date?: string;
  runtime?: number;
}

export interface TmdbSeasonDetail extends TmdbSeason {
  episodes: TmdbEpisode[];
}

export interface TmdbExternalIds {
  imdb_id: string | null;
  tvdb_id?: number | null;
}

export interface TmdbPaginatedResults<T> {
  page: number;
  results: T[];
  total_pages: number;
  total_results: number;
}
