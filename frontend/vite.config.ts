import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    // Bind explicitly to 0.0.0.0 (IPv4) — `host: true` resolves to IPv6 on some Node versions
    // and iOS can be picky about that. Explicit IPv4 binding works everywhere, including
    // mobile devices on the same Wi-Fi hitting http://<lan-ip>:5173.
    host: "0.0.0.0",
    // Accept any Host header — covers LAN Bonjour names (foo.local) and bare LAN IPs.
    allowedHosts: true,
    // Single-origin proxy: frontend uses relative URLs, Vite forwards backend paths to
    // localhost:8001. Keeps the bundle host-agnostic so phones on the LAN don't need a
    // separate API base URL.
    proxy: {
      "/resolve": "http://localhost:8001",
      "/healthz": "http://localhost:8001",
      "/readyz": "http://localhost:8001",
      "/version": "http://localhost:8001",
      "/stream": "http://localhost:8001",
      "/iptv": "http://localhost:8001",
    },
  },
});
