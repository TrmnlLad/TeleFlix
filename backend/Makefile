.PHONY: help install dev run test lint typecheck format check clean docker-build docker-up docker-down openapi explore

help:
	@echo "Available targets:"
	@echo "  install      Install dependencies (uv sync)"
	@echo "  dev          Run API with auto-reload on :8001"
	@echo "  run          Run API (no reload)"
	@echo "  test         Run pytest"
	@echo "  lint         Run ruff check"
	@echo "  typecheck    Run mypy"
	@echo "  format       Run ruff format"
	@echo "  check        lint + typecheck + test"
	@echo "  openapi      Dump openapi.json for frontend codegen"
	@echo "  explore      Interactive CLI to test a title end-to-end (requires running backend)"
	@echo "  docker-up    docker compose up"
	@echo "  docker-down  docker compose down"

install:
	uv sync

dev:
	uv run uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload

run:
	uv run uvicorn app.main:app --host 0.0.0.0 --port 8001

test:
	uv run pytest

lint:
	uv run ruff check app tests

typecheck:
	uv run mypy app

format:
	uv run ruff format app tests
	uv run ruff check --fix app tests

check: lint typecheck test

openapi:
	uv run python -c "import json; from app.main import app; print(json.dumps(app.openapi(), indent=2))" > openapi.json
	@echo "Wrote openapi.json"

explore:
	uv run python scripts/explore.py

docker-build:
	docker compose build

docker-up:
	docker compose up

docker-down:
	docker compose down

clean:
	rm -rf .pytest_cache .mypy_cache .ruff_cache .coverage htmlcov dist build
	find . -type d -name __pycache__ -exec rm -rf {} +
