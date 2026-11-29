// Cuevana3 (Spanish VOD) — shapes mirror backend Pydantic models in
// app/api/cuevana.py. We don't go through the auto-generated openapi
// types here because the cuevana surface is new + small; hand-typed
// keeps churn low while the API stabilizes.

export interface CuevanaGenre {
  name: string;
  slug: string | null;
}

export type CuevanaContentType = "movie" | "series";

export interface CuevanaItem {
  post_id: number;
  title: string;
  type: CuevanaContentType;
  /** Path on cuevana3.sc (e.g. /peliculas-online/119902/the-jester-2-...). */
  cuevana_path: string;
  poster_url: string | null;
  release: string | null;
  rating: number | null;
  genres: CuevanaGenre[];
}

export interface CuevanaSearchResponse {
  items: CuevanaItem[];
}

export interface CuevanaListResponse {
  items: CuevanaItem[];
  page: number;
  total_pages: number;
  total_items: number;
}

export interface CuevanaEpisode {
  season_number: number;
  episode_number: number;
  name: string;
  overview: string | null;
  runtime_minutes: number | null;
  still_url: string | null;
  /** Slug on cuevana3 (e.g. /ver-el-episodio/95296/episodio-1-de-los-soprano-...). */
  slug: string;
}

export interface CuevanaEpisodesResponse {
  series_post_id: number;
  total_episodes: number;
  /** Outer list = seasons in order; inner list = episodes in air order. */
  seasons: CuevanaEpisode[][];
}

/** Episode from the alternative (pelisplushd) index.
 *
 * Structurally a CuevanaEpisode with everything but the numbers optional —
 * that source exposes S/E and a display name, but no overview/runtime/still.
 * Kept assignable to the same row component so the grid renders either source
 * without branching. */
export interface SecondSourceEpisode {
  season_number: number;
  episode_number: number;
  name: string | null;
  overview: string | null;
  runtime_minutes: number | null;
  still_url: string | null;
  slug: string | null;
}

export interface SecondSourceEpisodesResponse {
  source: string;
  series_url: string;
  total_episodes: number;
  seasons: SecondSourceEpisode[][];
}

export interface CuevanaEmbed {
  server: string;
  url: string;
  quality: string | null;
  audio: string | null;
}

export interface CuevanaEmbedResponse {
  embeds: CuevanaEmbed[];
  /** First Spanish-audio embed when present, else first available. */
  recommended_url: string | null;
  cuevana_iframe_url: string;
}

export interface CuevanaResolveResponse {
  /** Relative URL on our backend — `/cuevana/stream/{id}/playlist.m3u8`
   * for HLS, `/cuevana/stream/{id}/segment` for MP4. Frontend prepends
   * its API base. */
  stream_url: string;
  kind: "hls" | "mp4";
  provider_used: string;
  /** Which upstream catalog actually served the stream — `cuevana`
   * for the default cuevana3 path, `repelisplus` when cuevana had
   * no embeds and we fell back to repelisplus.buzz. */
  source: "cuevana" | "repelisplus";
  /** Hostname of the captured upstream CDN (e.g. `playnixes.com`). */
  upstream_host: string | null;
  providers_tried: string[];
  cached: boolean;
}
