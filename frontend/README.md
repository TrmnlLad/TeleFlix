# FlixPop Frontend

A search-driven streaming UI for the FlixPop backend.

Spec: [`../docs/frontend-spec.md`](../docs/frontend-spec.md).

## Quick start

```bash
cp .env.example .env
# .env already has VITE_FLIXPOP_BASE; paste your TMDB read access token into VITE_TMDB_TOKEN
pnpm install
pnpm gen:all   # snapshots backend openapi.json + generates TS types
pnpm dev       # http://localhost:5174
```

The backend must be running on `localhost:8001` (`cd ../backend && make dev`).

## Scripts

| Command | Purpose |
|---|---|
| `pnpm dev` | Vite dev server on :5173 |
| `pnpm build` | Production build → `dist/` |
| `pnpm typecheck` | `tsc -b --noEmit` |
| `pnpm lint` | ESLint |
| `pnpm format` | Prettier |
| `pnpm gen:api:snapshot` | Pulls a fresh `openapi.json` from the running backend code (no server needed) |
| `pnpm gen:api` | Regenerates `src/api/flixpop/schema.ts` from the snapshot |
| `pnpm gen:all` | Both of the above |

## Attribution

UI primitives and Tailwind theme tokens are derived from [Seerr](https://github.com/seerr-team/seerr) (MIT). See [`NOTICES.md`](./NOTICES.md).
