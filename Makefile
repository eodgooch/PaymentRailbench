.PHONY: help dev readonly-password down logs migrate scenario night reconcile close-day mcp test test-unit lint fmt hooks

UV ?= uv
# Host ports, overridable when something else already listens on them.
export POSTGRES_HOST_PORT ?= 5432
export LEDGER_HOST_PORT ?= 8000
export SIMULATOR_HOST_PORT ?= 8100
# The development password of the read-only role the MCP server logs in as (migration 0012
# gives it none). Not a secret: like Postgres's own `railbench`, it only opens make dev's
# local database.
LEDGER_READONLY_PASSWORD ?= railbench_readonly

help:
	@echo "make dev       start Postgres, the Ledger API and the Simulator; wait until healthy"
	@echo "make down      stop the stack and delete its data"
	@echo "make logs      follow the stack's logs"
	@echo "make scenario  run one Scenario (SCENARIO=scenarios/<name>.yaml [SEED=n] [KEEP=1]) against make dev's Postgres"
	@echo "make night     run the Night (SEED=n, default 2026 [PAYOUTS=n] [KEEP=1]) and write build/night/index.html"
	@echo "make reconcile reconcile one Banking Day (DAY=YYYY-MM-DD) in make dev's database"
	@echo "make close-day close one Banking Day (DAY=YYYY-MM-DD OPERATOR=id [OVERRIDE_REASON=...])"
	@echo "make mcp       run the read-only MCP server over stdio, as railbench_readonly ([AS_OF=ISO time])"
	@echo "make test      run every test (integration tests need Docker)"
	@echo "make test-unit run the unit tests only"
	@echo "make lint      ruff, ruff format --check, mypy --strict"
	@echo "make fmt       apply ruff fixes and formatting"
	@echo "make hooks     install the pre-commit hooks (gitleaks, ruff)"

dev:
	docker compose up --build --detach --wait ledger simulator
	@$(MAKE) --no-print-directory readonly-password
	@curl -fsS http://localhost:$(LEDGER_HOST_PORT)/health && echo
	@curl -fsS http://localhost:$(SIMULATOR_HOST_PORT)/health && echo

# Lets the read-only role log in to make dev's database, with LEDGER_READONLY_PASSWORD.
readonly-password:
	@docker compose exec -T postgres psql -q -U railbench -d railbench -v ON_ERROR_STOP=1 \
		-c "ALTER ROLE railbench_readonly PASSWORD '$(LEDGER_READONLY_PASSWORD)'"

down:
	docker compose down -v

logs:
	docker compose logs -f

migrate:
	$(UV) run alembic upgrade head

SCENARIO ?= scenarios/ach-pull-out-of-order.yaml
scenario:
	$(UV) run python -m railbench.scenarios run $(SCENARIO) $(if $(SEED),--seed $(SEED)) $(if $(KEEP),--keep)

# The commit the Night's report names: pass COMMIT= to leave it off.
COMMIT ?= $(shell git rev-parse --short=12 HEAD 2>/dev/null)
night:
	$(UV) run python -m railbench.night $(if $(SEED),--seed $(SEED)) $(if $(PAYOUTS),--payouts $(PAYOUTS)) \
		$(if $(COMMIT),--commit $(COMMIT)) $(if $(KEEP),--keep)

reconcile:
	$(UV) run python -m railbench.reconciliation reconcile $(DAY)

close-day:
	$(UV) run python -m railbench.daily_close close-day $(DAY) --operator "$(OPERATOR)" \
		$(if $(OVERRIDE_REASON),--override-reason "$(OVERRIDE_REASON)")

mcp:
	$(UV) run python -m railbench.mcp_server $(if $(AS_OF),--as-of $(AS_OF))

test:
	$(UV) run pytest

test-unit:
	$(UV) run pytest -m "not integration"

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy

fmt:
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

hooks:
	$(UV) run pre-commit install
