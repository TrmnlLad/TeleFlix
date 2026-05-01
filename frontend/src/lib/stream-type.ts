// URL → engine sniffer for the IPTV player.
// hls.js handles .m3u8; mpegts.js (added in v2 step 11) handles raw .ts;
// .mp4 is native <video src>. .mkv lands in the unplayable-modal flow.

export type StreamEngine = "hls" | "mpegts" | "native" | "unplayable";

export function detectEngine(url: string): StreamEngine {
  const lower = url.toLowerCase().split("?")[0];
  if (lower.endsWith(".m3u8")) return "hls";
  if (lower.endsWith(".ts")) return "mpegts";
  if (lower.endsWith(".mp4")) return "native";
  if (lower.endsWith(".mkv")) return "unplayable";
  // Default to hls — IPTV live URLs from the proxy are .m3u8 by convention.
  return "hls";
}
