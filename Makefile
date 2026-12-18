.ONESHELL:
.PHONY: test run run_coverage report_coverage development-diff-cover uninstall build install setup deploy down link-cli

DYDX ?= 0
ENV_FILE := setup/environment.yml
PYTHON ?= python
CLOUDRUN_IMAGE ?= hummingbot-cloudrun:local
CLOUDRUN_DEMO_IMAGE ?= hummingbot-cloudrun:demo
BUILD_JOBS ?= 2
CLOUDRUN_CONFIG ?= deploy/cloudrun/service.example.yaml
CLOUDRUN_PROJECT ?=
CLOUDRUN_REGION ?= asia-southeast1
CLOUDRUN_EVIDENCE ?= build/e2e-offline/result.json
OFFLINE_OKX_TRADING_ENV ?= demo
OFFLINE_E2E_SHARD ?=
MM_LOAD_PROFILE ?= all
MM_LOAD_VOLATILITY_DEFENSE ?= false
MM_LOAD_TRACE ?= false
MM_LOAD_ENHANCEMENTS ?= false
MM_PROCESS_CPUS ?= 1
MM_PROCESS_SECONDS ?= 90
MM_LOAD_CPUS ?= 2
MM_LOAD_DAILY_CACHE_TTL_SECONDS ?= 15
ifeq ($(DYDX),1)
  ENV_FILE := setup/environment_dydx.yml
endif

.PHONY: swagger swagger-check swagger-backend-check
# Contract updates require the backend Python environment and installed dashboard dependencies.
# Stop on backend failure so FE types cannot be generated from a stale schema.
swagger:
	$(PYTHON) -m hummingbot.cli.swagger && pnpm --dir dashboard run api:generate

swagger-check: swagger-backend-check
	pnpm --dir dashboard run api:check

# Python-only CI lane; the frontend CI lane checks the generated TypeScript artifact.
swagger-backend-check:
	$(PYTHON) -m hummingbot.cli.swagger --check

test:
	coverage run $(COVERAGE_RUN_ARGS) -m pytest \
	--ignore="test/integration" \
 	--ignore="test/mock" \
 	--ignore="test/hummingbot/connector/exchange/ndax/" \
 	--ignore="test/hummingbot/connector/derivative/dydx_v4_perpetual/" \
 	--ignore="test/connector/utilities/oms_connector/" \
 	--ignore="test/hummingbot/strategy/amm_arb/" \
	--ignore="test/hummingbot/strategy/cross_exchange_market_making/" $(PYTEST_ARGS)

run_coverage: test
	coverage report
	coverage html

report_coverage:
	coverage report
	coverage html

development-diff-cover:
	coverage xml
	diff-cover --compare-branch=origin/development coverage.xml

build:
	docker build --target release --build-arg BUILD_JOBS=$(BUILD_JOBS) -t hummingbot/hummingbot${TAG} -f Dockerfile .

.PHONY: test-okx-replay test-okx-soak
test-okx-replay:
	$(PYTHON) -m test.hummingbot.connector.okx_lifecycle_replay --cases 2048

OKX_SOAK_SECONDS ?= 300
OKX_SOAK_SEED ?= 2048
test-okx-soak:
	$(PYTHON) -m test.hummingbot.connector.okx_lifecycle_replay --seed "$(OKX_SOAK_SEED)" --seconds "$(OKX_SOAK_SECONDS)" --cases 1

.PHONY: build-cloudrun test-cloudrun-regression test-e2e-offline review-cloudrun-config deploy-cloudrun
test-cloudrun-regression: test-okx-replay
	set -eu
	$(PYTHON) -m pytest -q test/hummingbot/client/config
	$(PYTHON) -m pytest -q test/hummingbot/client/test_performance.py
	$(PYTHON) -m pytest -q test/hummingbot/cli test/hummingbot/model test/hummingbot/client/test_runner.py \
		test/hummingbot/connector/test_markets_recorder.py \
		test/hummingbot/connector/test_client_order_tracker.py \
		test/hummingbot/connector/test_terminal_cancel_ack.py \
		test/hummingbot/connector/test_okx_lifecycle.py \
		test/hummingbot/core/test_balance_verifier.py \
		test/hummingbot/connector/test_held_fill_proof_reads.py \
		test/hummingbot/connector/test_trade_fee_replay.py \
		test/hummingbot/connector/test_recorder_history_retention.py \
		test/hummingbot/connector/exchange/okx test/hummingbot/connector/derivative/okx_perpetual \
		test/hummingbot/core/test_trading_core.py test/hummingbot/core/test_engine_diagnostics.py test/hummingbot/core/web_assistant \
		test/hummingbot/core/test_ownership_order_refresh.py \
		test/hummingbot/core/test_terminal_read_fairness.py \
		test/hummingbot/core/test_overview_coverage.py \
		test/hummingbot/core/test_overview_eligibility.py \
		test/hummingbot/core/test_overview_market_observations.py \
		test/hummingbot/core/test_overview_recovery.py \
		test/hummingbot/core/test_submission_admission_fairness.py \
		test/hummingbot/core/test_submission_send_priority.py \
		test/hummingbot/core/test_strategy_startup_read_fairness.py \
		test/hummingbot/connector/test_managed_pending_polling.py \
		test/hummingbot/core/test_recovery.py test/hummingbot/core/test_recovery_exchange.py \
		test/hummingbot/core/test_halt_diagnostics.py \
		test/hummingbot/core/test_checkpoint_recovery.py \
		test/hummingbot/core/test_reduction_auto_recovery.py \
		test/hummingbot/core/test_uncertain_order_reservations.py \
		test/hummingbot/strategy/test_strategy_v2_base.py \
		test/hummingbot/strategy/test_mm_initial_position_bootstrap.py \
		test/hummingbot/strategy_v2/executors/test_executor_orchestrator.py \
		test/hummingbot/strategy_v2/executors/test_flat_hedge_checkpoint.py \
		test/hummingbot/strategy_v2/executors/test_report_snapshots.py \
		test/hummingbot/strategy_v2/executors/test_report_cost_boundaries.py \
		test/hummingbot/strategy_v2/executors/test_startup_performance_batch.py \
		test/hummingbot/strategy_v2/executors/test_mm_drawdown_reports.py \
		test/hummingbot/strategy_v2/executors/test_executor_retention.py \
		test/hummingbot/strategy_v2/executors/test_terminal_position_checkpoint.py \
		test/hummingbot/strategy_v2/executors/test_reduction_runtime_projection.py \
		test/hummingbot/strategy_v2/executors/test_reduction_valuation.py \
		test/hummingbot/strategy_v2/executors/test_reduction_cost_basis.py \
		test/hummingbot/strategy_v2/executors/test_managed_quote_wakeup.py \
		test/hummingbot/strategy_v2/executors/test_managed_entry_wakeup.py \
		test/hummingbot/strategy_v2/executors/test_entry_account_progress.py \
		test/hummingbot/strategy_v2/executors/test_managed_terminal_publication.py \
		test/hummingbot/strategy_v2/executors/test_action_report_barrier.py \
		test/hummingbot/strategy_v2/executors/test_executor_identity.py \
		test/hummingbot/strategy_v2/executors/order_executor \
		test/hummingbot/strategy_v2/test_runnable_base.py \
		test/hummingbot/strategy_v2/executors/position_executor
	$(PYTHON) -m pytest -q test/hummingbot/connector/test_okx_environment.py \
		test/hummingbot/connector/test_credential_adapter.py test/hummingbot/connector/test_cleanup_positions_reader.py \
		test/hummingbot/core/test_credential_encryption.py test/hummingbot/core/test_gcp_key_provider.py test/hummingbot/core/test_gcp_kms_rest.py \
		test/hummingbot/connector/test_okx_order_status.py \
		test/hummingbot/connector/test_okx_expiry_rejection.py \
		test/hummingbot/connector/test_okx_environment_transport.py \
		test/hummingbot/connector/test_okx_account_observations.py \
		test/hummingbot/core/test_mm_session.py test/hummingbot/core/test_admin_reconciliation.py test/hummingbot/core/test_funding_sync.py \
		test/hummingbot/core/test_mm_until_stopped.py \
		test/hummingbot/core/test_event_logger_retention.py \
		test/hummingbot/core/test_reconciliation_cancellation.py \
		test/hummingbot/core/data_type/test_order_book_tracker.py \
		test/hummingbot/core/test_spot_outflow.py \
		test/hummingbot/core/test_spot_outflow_cooperative.py \
		test/hummingbot/core/test_spot_outflow_fairness.py \
		test/hummingbot/core/test_spot_terminal_proof.py \
		test/hummingbot/core/test_spot_outflow_future.py \
		test/hummingbot/core/test_spot_outflow_retention.py \
		test/hummingbot/core/test_unsent_rejection_retention.py \
		test/hummingbot/core/test_submission_block_logging.py \
		test/hummingbot/core/test_mm_liquidity.py \
		test/hummingbot/core/test_mm_quote_activity.py \
		test/hummingbot/core/test_mm_quote_wait.py \
		test/hummingbot/core/utils/test_read_retry.py \
		test/hummingbot/strategy_v2/controllers/test_life_mm.py \
		test/hummingbot/strategy_v2/controllers/test_perpetual_reduction.py \
		test/hummingbot/strategy_v2/controllers/test_reduction_controller.py \
		test/hummingbot/strategy_v2/controllers/test_mm_controller_wakeup.py \
		test/hummingbot/strategy_v2/controllers/test_reduction_fee_observation.py \
		test/hummingbot/strategy_v2/controllers/test_life_mm_exposure_decision.py \
		test/hummingbot/strategy_v2/controllers/test_inventory_cap_lifecycle.py \
		test/hummingbot/strategy_v2/controllers/test_quote_withdrawal_lifecycle.py \
		test/hummingbot/strategy_v2/controllers/test_spread_rejection_lifecycle.py \
		test/hummingbot/strategy_v2/controllers/test_filled_entry_handoff.py \
		test/hummingbot/strategy_v2/controllers/test_quote_progress_replay.py \
		test/hummingbot/strategy_v2/controllers/test_quote_native_ack_replay.py \
		test/hummingbot/strategy_v2/controllers/test_quote_refresh_continuity.py \
		test/hummingbot/strategy_v2/controllers/test_quote_diagnostics.py \
		test/hummingbot/strategy_v2/controllers/test_life_mm_spread.py \
		test/hummingbot/strategy_v2/controllers/test_indicator_preparation.py \
		test/hummingbot/strategy_v2/controllers/test_volatility_defense.py \
		test/hummingbot/strategy_v2/controllers/test_quote_guard.py \
		test/hummingbot/strategy_v2/controllers/test_listing_bootstrap.py \
		test/hummingbot/strategy_v2/controllers/test_inventory_skew.py \
		test/hummingbot/strategy/pure_market_making/test_inventory_skew_calculator.py \
		test/hummingbot/strategy_v2/controllers/test_life_startup_availability.py \
		test/hummingbot/strategy_v2/controllers/test_reference_subscriptions.py \
		test/hummingbot/strategy_v2/controllers/test_controller_base.py \
		test/hummingbot/strategy_v2/controllers/test_controller_lifecycle.py \
		test/hummingbot/strategy_v2/test_runnable_base.py \
		test/hummingbot/strategy_v2/test_mm_drawdown.py \
		test/hummingbot/data_feed/test_market_data_provider.py test/hummingbot/data_feed/test_provider_shutdown.py

build-cloudrun:
	mkdir -p build
	docker buildx build --platform linux/amd64 --target cloudrun --load \
		--build-arg BUILD_JOBS=$(BUILD_JOBS) --build-arg COMMIT="$$(git rev-parse HEAD)" --metadata-file build/cloudrun-image.json \
		-t $(CLOUDRUN_IMAGE) -f Dockerfile .

.PHONY: build-cloudrun-demo
build-cloudrun-demo:
	set -eu
	docker image inspect $(CLOUDRUN_IMAGE) >/dev/null
	docker buildx build --platform linux/amd64 --load \
		--build-arg BOT_IMAGE=$(CLOUDRUN_IMAGE) \
		-t $(CLOUDRUN_DEMO_IMAGE) -f deploy/cloudrun/Dockerfile.demo .

test-e2e-offline:
	$(PYTHON) scripts/test_e2e_offline.py --image $(CLOUDRUN_IMAGE) --trading-env $(OFFLINE_OKX_TRADING_ENV) $(if $(CLOUDRUN_PREVIOUS_IMAGE),--previous-image $(CLOUDRUN_PREVIOUS_IMAGE),) $(if $(OFFLINE_E2E_SHARD),--shard "$(OFFLINE_E2E_SHARD)",)

.PHONY: test-mm-load test-mm-load-enhancements test-mm-load-defense
.PHONY: test-mm-process-isolation test-mm-oom
.PHONY: test-mm-economics test-mm-economics-probe
test-mm-economics:
	$(PYTHON) scripts/test_mm_economics.py

test-mm-economics-probe:
	$(PYTHON) scripts/test_mm_economics.py --probe

test-mm-load:
	$(PYTHON) scripts/test_mm_load.py --image $(CLOUDRUN_IMAGE) --profile $(MM_LOAD_PROFILE) --cpus $(MM_LOAD_CPUS) --daily-cache-ttl-seconds $(MM_LOAD_DAILY_CACHE_TTL_SECONDS) $(if $(filter true,$(MM_LOAD_TRACE)),--trace,) $(if $(filter true,$(MM_LOAD_ENHANCEMENTS)),--enhancements,) $(if $(filter true,$(MM_LOAD_VOLATILITY_DEFENSE)),--volatility-defense,)

test-mm-load-enhancements:
	$(MAKE) test-mm-load MM_LOAD_ENHANCEMENTS=true

test-mm-load-defense:
	$(MAKE) test-mm-load MM_LOAD_VOLATILITY_DEFENSE=true

# Diagnostic wrappers only; healthy budget violations still return nonzero.
test-mm-process-isolation:
	$(PYTHON) scripts/test_mm_process_isolation.py --image $(CLOUDRUN_IMAGE) --cpus $(MM_PROCESS_CPUS) --duration $(MM_PROCESS_SECONDS)

test-mm-oom:
	$(PYTHON) scripts/test_mm_oom.py --image $(CLOUDRUN_IMAGE)

review-cloudrun-config:
	$(PYTHON) scripts/review_cloudrun.py $(CLOUDRUN_CONFIG) --evidence $(CLOUDRUN_EVIDENCE)

deploy-cloudrun:
	set -eu
	[ -n "$(CLOUDRUN_PROJECT)" ] || { echo "Set CLOUDRUN_PROJECT explicitly before deployment." >&2; exit 1; }
	$(PYTHON) scripts/review_cloudrun.py "$(CLOUDRUN_CONFIG)" --evidence "$(CLOUDRUN_EVIDENCE)"
	gcloud run services replace "$(CLOUDRUN_CONFIG)" --project "$(CLOUDRUN_PROJECT)" --region "$(CLOUDRUN_REGION)"

.PHONY: migrate test-postgres
migrate:
	$(PYTHON) -m hummingbot.model.db_migration.postgres

test-postgres:
	$(PYTHON) scripts/test_postgres.py


uninstall:
	conda env remove -n hummingbot -y

install:
	@if ! command -v conda >/dev/null 2>&1; then \
		echo "Error: Conda is not found in PATH. Please install Conda or add it to your PATH."; \
		exit 1; \
	fi
	@mkdir -p logs
	@echo "Using env file: $(ENV_FILE)"
	@if conda env list | awk '{print $$1}' | grep -qx hummingbot; then \
		conda env update -n hummingbot -f "$(ENV_FILE)"; \
	else \
		conda env create -n hummingbot -f "$(ENV_FILE)"; \
	fi
	@if [ "$$(uname)" = "Darwin" ]; then \
		conda install -n hummingbot -y appnope; \
	fi
	@conda run -n hummingbot conda develop .
	@conda run -n hummingbot python -m pip install --no-deps -r setup/pip_packages.txt > logs/pip_install.log 2>&1
	@conda run -n hummingbot pre-commit install
	@if [ "$$(uname)" = "Linux" ] && command -v dpkg >/dev/null 2>&1; then \
		if ! dpkg -s build-essential >/dev/null 2>&1; then \
			echo "build-essential not found, installing..."; \
			sudo apt-get update && sudo apt-get upgrade -y && sudo apt-get install -y build-essential; \
		fi; \
	fi
	@conda run -n hummingbot --no-capture-output python setup.py build_ext --inplace
	@conda run -n hummingbot bash -c 'ln -sf "$(CURDIR)/bin/hbot" "$$CONDA_PREFIX/bin/hbot"'
	@echo "Done. Run: conda activate hummingbot && hbot --help"

link-cli:
	@src="$(CURDIR)/bin/hbot-host"; dir="$${HBOT_BIN:-}"; \
	if [ -z "$$dir" ]; then \
		for d in /usr/local/bin "$$HOME/.local/bin"; do \
			if [ -w "$$d" ] || { [ ! -e "$$d" ] && mkdir -p "$$d" 2>/dev/null; }; then dir="$$d"; break; fi; \
		done; \
	fi; \
	if [ -z "$$dir" ]; then \
		echo "No writable bin dir found (tried /usr/local/bin, ~/.local/bin)."; \
		echo "Set HBOT_BIN to a writable dir on your PATH and retry, e.g.  make link-cli HBOT_BIN=\$$HOME/.local/bin"; \
		exit 1; \
	fi; \
	mkdir -p "$$dir"; ln -sf "$$src" "$$dir/hbot"; \
	echo "Linked $$dir/hbot -> bin/hbot-host"; \
	case ":$$PATH:" in *":$$dir:"*) ;; *) echo "NOTE: add $$dir to your PATH to run 'hbot'." ;; esac; \
	echo "Now 'hbot <command>' dispatches to your source env or the docker container."

run:
	conda run -n hummingbot --no-capture-output ./bin/hummingbot_quickstart.py $(ARGS)

setup:
	@read -r -p "Include Gateway? [y/N] " ans; \
	if [ "$$ans" = "y" ] || [ "$$ans" = "Y" ]; then \
		echo "COMPOSE_PROFILES=gateway" > .compose.env; \
		echo "Gateway will be included."; \
	else \
		echo "COMPOSE_PROFILES=" > .compose.env; \
		echo "Gateway will NOT be included."; \
	fi

deploy:
	@if [ -f ./.compose.env ]; then set -a; . ./.compose.env; set +a; fi; \
	docker compose up -d

down:
	docker compose --profile gateway down
