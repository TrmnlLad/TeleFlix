// Single source of truth for the TeleFlix backend base URL.
//
// Why this exists: openapi-fetch (used by `apiClient` in api/teleflix/client.ts)
// has the base URL baked in via VITE_FLIXPOP_BASE, so all typed RPC calls go
// to the right place. But several call sites bypass the typed client and use
// bare `fetch()` or `<img src>` with relative paths:
//
//   - <img src="/iptv/image-proxy?u=..."> in lib/logo-url.ts
//   - fetch("/iptv/stream/live/N.m3u8") in routes/live-page.tsx (acquire)
//   - sendBeacon("/iptv/stream/release/...") in features/player/iptv-player.tsx
//   - fetch("/iptv/status?stream_ids=...") in api/iptv/hooks.ts
//   - fetch("/iptv/probe/N") in lib/channel-status-cache.ts (currently no-op)
//
// In `pnpm dev`, those relative paths work because Vite proxies /iptv to the
// backend. In a Capacitor APK the page origin is `http://localhost` (or
// `https://localhost`), so relative paths point at nowhere. apiUrl(path)
// returns an absolute URL when VITE_FLIXPOP_BASE is set, otherwise the
// relative path (preserves the dev-server proxy behavior).

import { env } from "@/lib/env";

const BASE = env.VITE_FLIXPOP_BASE || "";

/** Prepend VITE_FLIXPOP_BASE to a backend path. Idempotent for already-
 * absolute URLs. */
export function apiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  return BASE + path;
}
