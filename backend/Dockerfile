# TeleFlix backend: FastAPI + ffmpeg (NVENC-capable) + optional Chromium.
#
#   docker build -t teleflix-backend backend
#   docker build --build-arg WITH_BROWSER=0 -t teleflix-backend:slim backend
#
# ffmpeg comes from Jellyfin's build (jellyfin-ffmpeg7): NVENC/NVDEC, the
# CUDA filters (scale_cuda, hwupload_cuda) and AV1 NVENC on amd64, plus a
# working arm64 build. The NVIDIA driver libraries are NOT in the image; the
# NVIDIA Container Toolkit (or Docker Desktop's WSL2 GPU support) mounts the
# host's at run time, which is what lets one image run with or without a GPU.

# ── deps: resolve the locked environment once ───────────────────────────────
FROM python:3.12-slim-bookworm AS deps

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

COPY --from=ghcr.io/astral-sh/uv:0.5.31 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project


# ── runtime ─────────────────────────────────────────────────────────────────
FROM python:3.12-slim-bookworm AS runtime

ARG WITH_BROWSER=1
ARG TARGETARCH

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gnupg \
 && curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key \
      | gpg --dearmor -o /usr/share/keyrings/jellyfin.gpg \
 && echo "deb [arch=${TARGETARCH:-amd64} signed-by=/usr/share/keyrings/jellyfin.gpg] https://repo.jellyfin.org/debian bookworm main" \
      > /etc/apt/sources.list.d/jellyfin.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends jellyfin-ffmpeg7 \
 && ln -s /usr/lib/jellyfin-ffmpeg/ffmpeg /usr/local/bin/ffmpeg \
 && ln -s /usr/lib/jellyfin-ffmpeg/ffprobe /usr/local/bin/ffprobe \
 && apt-get purge -y gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd -r app && useradd -r -g app -d /app -s /usr/sbin/nologin app

WORKDIR /app
COPY --from=deps --chown=app:app /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/browsers

# The cuevana/repelisplus extractors drive a real Chromium. ~400 MB, so it
# can be left out (WITH_BROWSER=0); those two sources then report unavailable.
RUN if [ "$WITH_BROWSER" = "1" ]; then \
      patchright install --with-deps chromium && chmod -R a+rX /opt/browsers \
      && rm -rf /var/lib/apt/lists/*; \
    fi

COPY --chown=app:app alembic.ini ./
COPY --chown=app:app migrations/ ./migrations/
COPY --chown=app:app app/ ./app/

# Everything that must survive a container rebuild lives in /data.
ENV PROFILES_DB_PATH=/data/teleflix-profiles.sqlite \
    IPTV_EPG_DB_PATH=/data/iptv-epg.sqlite \
    IPTV_EPG_IMPORT_DIR=/data/iptv-epg-imports \
    TELEFLIX_REPORT_DIR=/data/benchmarks \
    TRANSCODE_WORK_DIR=/data/transcode \
    NVIDIA_DRIVER_CAPABILITIES=compute,video,utility
RUN mkdir -p /data/transcode /app/.cache && chown -R app:app /data /app/.cache
VOLUME ["/data"]

USER app
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8000/healthz || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*"]
