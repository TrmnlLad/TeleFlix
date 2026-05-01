.PHONY: help install dev backend frontend build build-apk clean

help:
	@echo "make install     Install backend (uv) and frontend (pnpm) deps"
	@echo "make dev         Run backend + frontend in parallel (Ctrl-C stops both)"
	@echo "make backend     Run backend only (uvicorn :8001)"
	@echo "make frontend    Run frontend only (vite :5173)"
	@echo "make build       Production frontend build (dist/)"
	@echo "make build-apk   Build Android debug APK (needs Java 21 + Android SDK)"
	@echo "make clean       Remove build artifacts and caches"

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
