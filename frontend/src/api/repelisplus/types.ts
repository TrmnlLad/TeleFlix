// Repelisplus second-source types. Shapes intentionally mirror
// CuevanaEmbedResponse / CuevanaResolveResponse so the same UI
// components (provider chips, iframe player, ad-free attribution)
// render either source with one code path.

export interface RepelisplusEmbed {
  server: string;
  url: string;
  quality: string | null;
  audio: string | null;
}

export interface RepelisplusEmbedsResponse {
  embeds: RepelisplusEmbed[];
  recommended_url: string | null;
  /** Canonical repelisplus page URL (the episode page for series, the
   * movie page for movies). Iframable as a last-resort fallback. */
  iframe_url: string;
}

export interface RepelisplusResolveResponse {
  stream_url: string;
  kind: "hls" | "mp4";
  provider_used: string;
  source: "repelisplus";
  upstream_host: string | null;
  providers_tried: string[];
  cached: boolean;
}
