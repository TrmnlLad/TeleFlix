# TeleFlix Backend

FastAPI service that:
- Resolves a TMDB title → embeddable VidFast.pro URL (and extracts a direct m3u8 from it).
- Proxies Xtream-Codes IPTV streams through a multi-account slot pool.
- Manages user profiles persisted in SQLite.

For setup and full architecture, see the [root README](../README.md).

## Layout

```
app/
  api/            HTTP routers (resolve, iptv, profiles, health, stream proxies)
  iptv/           Xtream-Codes client, slot pool, EPG, prefetch
  extractors/     Patchright-based VidFast m3u8 extractor
  resolvers/      TMDB + VidFast title resolution
  profiles/       User-profile DB + reconciliation
  middleware/     CORS, rate-limit, request id, error envelope
  cache/          Redis or in-process cache
  config.py       pydantic-settings (reads .env)
migrations/       Alembic migrations (run automatically on startup)
tests/            Unit + integration; e2e gated by RUN_E2E=1
scripts/          One-off probes / recon utilities
```

## Common commands

```bash
make install       # uv sync
make dev           # uvicorn on :8001 with reload
make test          # pytest
make check         # lint + typecheck + test
make openapi       # dump openapi.json (frontend uses this for codegen)
```

OpenAPI / Swagger UI: <http://localhost:8001/docs>

## Configuration

Every env var is documented in [`.env.example`](./.env.example). The minimum
to start is `TMDB_API_KEY`; IPTV is opt-in via `IPTV_ENABLED=true`.
