# TeleFlix web: the built SPA behind nginx, which also proxies every backend
# path to the API container, so browsers see a single origin.
FROM node:24-bookworm-slim AS build
ENV PNPM_HOME=/pnpm PATH=/pnpm:$PATH
RUN corepack enable
WORKDIR /src
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY . .
# Baked into the bundle at build time (Vite env). Relative API URLs: nginx proxies.
ARG VITE_TMDB_TOKEN
ARG VITE_BUILD_SHA=docker
ENV VITE_TMDB_TOKEN=$VITE_TMDB_TOKEN VITE_BUILD_SHA=$VITE_BUILD_SHA VITE_FLIXPOP_BASE=
RUN pnpm exec vite build

FROM nginx:1.27-alpine
COPY docker/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /src/dist /usr/share/nginx/html
ENV BACKEND_UPSTREAM=backend:8000 TRANSCODE_WORKER_TOKEN=
EXPOSE 80
HEALTHCHECK --interval=15s --timeout=3s --retries=3 CMD wget -qO- http://127.0.0.1/ >/dev/null || exit 1
