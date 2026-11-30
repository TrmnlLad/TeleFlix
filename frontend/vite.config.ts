import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";
import fs from "node:fs";

// Single-origin proxy: the frontend uses relative URLs and this server forwards
// backend paths to the API on the same machine. Keeping the bundle host-agnostic
// is what lets phones/TVs on the LAN hit http://<whatever-ip>:5174 with no
// per-network rebuild — see the VITE_FLIXPOP_BASE comment in .env.
//
// Target is 127.0.0.1, NOT localhost: uvicorn binds 0.0.0.0, which is IPv4-only,
// while Node resolves "localhost" to ::1 first on macOS. That mismatch yields
// ECONNREFUSED on every proxied call.
const API = "http://127.0.0.1:8001";

// Every path prefix the backend owns must be listed here, or the request falls
// through to Vite's SPA fallback and the caller gets index.html where it expected
// JSON. Cross-check against `curl -s localhost:8001/openapi.json` after adding a
// router. `/stream` is deliberately included even though it is absent from the
// OpenAPI schema (the HLS proxy router sets include_in_schema=False).
//
// /cuevana is the one prefix the SPA and the backend SHARE, so it needs a regex
// rather than a plain prefix. It is written as a DENYLIST (proxy everything
// except the two client-side route shapes) rather than an allowlist of backend
// endpoints. That direction matters: an allowlist silently breaks every backend
// route added later, which is exactly how /cuevana/stream/** — the ad-free HLS
// proxy — ended up returning index.html to the video player. With the negative
// lookahead, new backend endpoints are proxied automatically and only these two
// SPA shapes are carved out:
//   /cuevana/series/123  -> SPA (detail)   /cuevana/series          -> backend (list)
//   /cuevana/movie/123   -> SPA (detail)   /cuevana/movies          -> backend (list)
//                                          /cuevana/stream/<id>/... -> backend (HLS)
const CUEVANA_SPA_AWARE = "^/cuevana/(?!movie/|series/)";

// The backend bakes its own public origin into rewritten HLS playlists (every
// segment ref becomes an absolute URL — see _rewrite_playlist's docstring: iOS
// native HLS resolves path-absolute refs against the DOCUMENT origin, so
// absolute is the only unambiguous form). It derives that origin from
// X-Forwarded-Host, falling back to Host.
//
// Vite's default `changeOrigin: true` overwrites Host with the proxy TARGET, so
// the backend saw "127.0.0.1:8001" and emitted segment URLs pointing at
// 127.0.0.1 — which on a phone means the PHONE, so every segment fetch died and
// the player hung on "Loading stream…". Preserve the real client-facing Host and
// send the X-Forwarded-* set so the backend advertises an origin LAN devices can
// actually reach. Safe here because the target is our own single-vhost backend.
const opts = { target: API, changeOrigin: false, xfwd: true };

const proxy = {
  "/resolve": opts,
  "/healthz": opts,
  "/auth": opts,
  "/readyz": opts,
  "/version": opts,
  "/stream": opts,
  "/iptv": opts,
  "/profiles": opts,
  "/accounts": opts,
  "/repelisplus": opts,
  "/transcode": opts,
  "/metrics": opts,
  [CUEVANA_SPA_AWARE]: opts,
};

// HTTPS mode (`pnpm dev:https`, port 5175). VidFast's embed needs WebCrypto
// (crypto.subtle), which only exists in a secure context, and an https iframe
// is only a secure context if every ancestor page is secure too. localhost
// and 127.0.0.1 count as secure over plain http, but http://192.168.x.x and
// http://foo.local don't. Embedded from those, the player dies with
// "(555) Oops! Something went wrong" before it fetches anything (no stream,
// no subtitles). LAN devices that want the VidFast player (subtitles) use
// https://<lan-ip>:5175. Plain http on 5174 stays as it was and falls back
// to ad-free HLS (see src/lib/embed-origin.ts).
// Certs: self-signed, generated into ./certs (see certs/README.md).
const useHttps = process.env.TELEFLIX_HTTPS === "1";
const https = useHttps
  ? {
      key: fs.readFileSync(path.resolve(__dirname, "certs/teleflix-key.pem")),
      cert: fs.readFileSync(path.resolve(__dirname, "certs/teleflix-cert.pem")),
    }
  : undefined;
const port = useHttps ? 5175 : 5174;

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    // 5173 is taken by a parallel project on this machine — see ../docs/notes if reviving.
    port,
    https,
    strictPort: true,
    // Bind explicitly to 0.0.0.0 (IPv4) — `host: true` resolves to IPv6 on some Node versions
    // and iOS can be picky about that. Explicit IPv4 binding works everywhere, including
    // mobile devices on the same Wi-Fi hitting http://<lan-ip>:5174.
    host: "0.0.0.0",
    // Accept any Host header — covers LAN Bonjour names (foo.local) and bare LAN IPs.
    allowedHosts: true,
    proxy,
  },
  // `vite preview` does not inherit server.proxy, so a built bundle served from
  // dist/ would lose every backend route. Mirror it explicitly.
  preview: {
    port,
    https,
    strictPort: true,
    host: "0.0.0.0",
    allowedHosts: true,
    proxy,
  },
});
