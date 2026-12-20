# Common tasks. Run `make help` for the list.

.PHONY: help sync lint fmt test test-db test-warehouse warehouse up down logs drill drill-hang eval-smoke load fake-a fake-b run

# A separate database: the PostgreSQL tests drop and recreate their tables.
TEST_DB_URL ?= postgresql://switchyard:switchyard-local-only@127.0.0.1:5432/switchyard_test

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

sync: ## Install dependencies into .venv
	uv sync

lint: ## Check style and common bugs
	uv run ruff check .
	uv run ruff format --check .

fmt: ## Format and auto-fix
	uv run ruff format .
	uv run ruff check --fix .

test: ## Unit and API tests (no database needed)
	uv run pytest -q

test-db: ## All tests, including PostgreSQL ones, in a test database on the Compose Postgres
	docker compose up -d --wait postgres
	docker compose exec -T postgres sh -c 'createdb -U switchyard switchyard_test 2>/dev/null || true'
	SWITCHYARD_TEST_DATABASE_URL=$(TEST_DB_URL) uv run pytest -q

test-warehouse: ## The warehouse's tests: loader, dbt models on DuckDB, BigQuery loader (Phase 4)
	cd warehouse && uv sync --extra bigquery && uv run pytest -q

warehouse: ## Load the running stack's logs and eval results, build the models, check them
	mkdir -p data/warehouse
	docker compose --profile warehouse run --rm warehouse run
	docker compose --profile warehouse run --rm warehouse reconcile

up: ## Start the local stack (gateway, Postgres, fakes, tracing, metrics, dashboards)
	docker compose up -d --build --wait

down: ## Stop the local stack and delete its data
	docker compose down -v

logs: ## Follow the gateway's logs
	docker compose logs -f gateway

drill: ## Phase 1 failure drill: rate limits, failover, ledger reconciliation
	uv run python scripts/drill.py --report drill-report.json

drill-hang: ## The same drill, with the primary provider hanging instead of failing
	uv run python scripts/drill.py --outage hang --report drill-report-hang.json

eval-smoke: ## The eval engine's smoke test against the running stack (Phase 3)
	uv run python scripts/eval_smoke.py

load: ## Locust at 100 requests/s for 2 minutes (set SWITCHYARD_API_KEY first)
	uv run --group load locust -f scripts/locustfile.py --host http://127.0.0.1:8080 \
		--headless --users 100 --spawn-rate 20 --run-time 2m

fake-a: ## Run fake provider A on :9001 without Docker
	FAKE_PROVIDER_NAME=fake-a FAKE_PROVIDER_HOST=127.0.0.1 FAKE_PROVIDER_PORT=9001 \
		uv run switchyard-fake-provider

fake-b: ## Run fake provider B on :9002 without Docker
	FAKE_PROVIDER_NAME=fake-b FAKE_PROVIDER_HOST=127.0.0.1 FAKE_PROVIDER_PORT=9002 \
		uv run switchyard-fake-provider

run: ## Run the gateway without Docker (in-memory store; start fake-a and fake-b first)
	SWITCHYARD_CONFIG_PATH=$${SWITCHYARD_CONFIG_PATH:-config/local.yaml} \
		SWITCHYARD_ADMIN_TOKEN=$${SWITCHYARD_ADMIN_TOKEN:-local-admin-token} \
		SWITCHYARD_HOST=127.0.0.1 uv run switchyard-gateway
