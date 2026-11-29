.PHONY: help install dev backend frontend build build-apk clean up up-gpu up-worker observability down logs ps doctor bench bench-quick

help:
	@echo "make install     Install backend (uv) and frontend (pnpm) deps"
	@echo "make dev         Run backend + frontend in parallel (Ctrl-C stops both)"
	@echo "make backend     Run backend only (uvicorn :8001)"
	@echo "make frontend    Run frontend only (vite :5173)"
	@echo "make build       Production frontend build (dist/)"
	@echo "make build-apk   Build Android debug APK (needs Java 21 + Android SDK)"
	@echo "make clean       Remove build artifacts and caches"
	@echo ""
	@echo "Docker (see README → Run with Docker):"
	@echo "make up          Build and start TeleFlix (CPU)  → http://localhost:8080"
	@echo "make up-gpu      Same, with the NVIDIA GPU (NVENC/NVDEC)"
	@echo "make up-worker   GPU + lend it to another TeleFlix on the LAN"
	@echo "make observability  Add Prometheus + Grafana   → http://localhost:3000"
	@echo "make doctor      What the backend container can encode (CPU/GPU)"
	@echo "make bench       CPU vs GPU live-transcode benchmark (~10 min)"
	@echo "make down        Stop everything"

install:
	cd backend && uv sync
	cd frontend && pnpm install

# Runs both with `make -j2` so Ctrl-C kills both at once.
dev:
	@$(MAKE) -j2 backend frontend

backend:
	cd backend && uv run uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload

frontend:
	cd frontend && pnpm dev

build:
	cd frontend && pnpm build

build-apk:
	cd frontend && pnpm cap:apk

clean:
	rm -rf frontend/dist frontend/node_modules
	rm -rf frontend/android/app/build frontend/android/build frontend/android/.gradle
	rm -rf frontend/android/app/src/main/assets/public
	rm -rf backend/.venv backend/.cache backend/.pytest_cache backend/.mypy_cache backend/.ruff_cache backend/.coverage
	find . -type d -name "__pycache__" -not -path "*/node_modules/*" -exec rm -rf {} + 2>/dev/null || true

# ── Docker ──────────────────────────────────────────────────────────────────
COMPOSE      ?= docker compose
GPU_FILES    := -f docker-compose.yml -f docker-compose.gpu.yml
WORKER_FILES := $(GPU_FILES) -f docker-compose.worker.yml

.env:
	cp .env.example .env
	@echo "Created .env, now put your TMDB token in it." && false

up: .env
	$(COMPOSE) up -d --build

up-gpu: .env
	$(COMPOSE) $(GPU_FILES) up -d --build

up-worker: .env
	$(COMPOSE) $(WORKER_FILES) up -d --build

observability: .env
	$(COMPOSE) --profile observability up -d

down:
	$(COMPOSE) --profile observability down

logs:
	$(COMPOSE) logs -f --tail=100

ps:
	$(COMPOSE) ps

doctor:
	$(COMPOSE) exec backend python -c "import json; from app.transcode.capabilities import probe, find_ffmpeg; from app.transcode.gpu import GpuSampler; print(json.dumps({**probe(find_ffmpeg()).to_dict(), 'gpus': [g.to_dict() for g in GpuSampler().sample()]}, indent=2))"

bench:
	$(COMPOSE) exec backend python -m app.transcode.bench

bench-quick:
	$(COMPOSE) exec backend python -m app.transcode.bench --quick
