# TeleFlix Frontend

React + Vite + Tailwind UI. Wraps into an Android APK via Capacitor 8.

For setup and the full project story, see the [root README](../README.md).

## Layout

```
src/
  routes/       Pages (home, live, movies, tv, watch, …)
  features/     Feature blocks (player, iptv, discover, search, title)
  components/   Reusable UI (rows, cards, profile picker, …)
  api/          Typed clients (teleflix, tmdb, iptv)
  lib/          Helpers (api-fetch, env, spatial-nav, …)
  stores/       Zustand stores (profile, recents, …)
  plugins/      Capacitor plugin shims (iptv-native, remote-cursor)
android/        Capacitor Android project (Kotlin + ExoPlayer host)
```

## Common commands

```bash
pnpm install
pnpm dev            # Vite on :5173
pnpm build          # production build → dist/
pnpm typecheck
pnpm gen:all        # regenerate OpenAPI types from the backend
pnpm cap:apk        # build Android debug APK (requires Java 21 + Android SDK)
```

## Configuration

`VITE_API_BASE` and `VITE_TMDB_TOKEN` — see [`.env.example`](./.env.example).

The Android APK reads the same `VITE_API_BASE` at build time and bakes it
into the bundled JS, so set it BEFORE `pnpm cap:apk`.

## Attribution

UI primitives and Tailwind theme tokens are derived from
[Seerr](https://github.com/seerr-team/seerr) (MIT). See [`NOTICES.md`](./NOTICES.md).
