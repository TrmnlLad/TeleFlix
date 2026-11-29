# FlixPop Scraper

Resolves a movie/series title (+ season/episode for TV) to an embeddable VidFast.pro URL.

Spec: [`../docs/scraper-spec.md`](../docs/scraper-spec.md).

## Quick start

```bash
cp .env.example .env
# put your TMDB v4 read access token in TMDB_API_KEY
uv sync
make dev          # http://localhost:8001
```

OpenAPI / Swagger UI: <http://localhost:8001/docs>

## Resolve example

```bash
curl -X POST http://localhost:8001/resolve \
  -H 'content-type: application/json' \
  -d '{"title":"Brooklyn Nine-Nine","type":"series","season":3,"episode":1}'
```

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/resolve` | Resolve title → VidFast page URL |
| `GET` | `/healthz` | Liveness |
| `GET` | `/readyz` | Readiness incl. Redis + upstream reachability |
| `GET` | `/version` | Build metadata |

## Development

```bash
make check        # lint + typecheck + test
make test         # pytest only
make openapi      # dump openapi.json for frontend codegen
```

E2E smoke tests against real upstreams are gated:

```bash
RUN_E2E=1 uv run pytest -m e2e
```
