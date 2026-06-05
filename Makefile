# DataHub + Keycloak SSO — task runner.
#
# Common flows:
#   make up        # bring up ArgoCD, Keycloak, DataHub (idempotent)
#   make forward   # open the four port-forwards (tmux)
#   make seed      # populate DataHub domains/products/datasets/policies
#   make test      # smoke + integration tests
#   make verify    # forward + seed + test (against a running cluster)
#   make down      # force-clear the datahub/keycloak/argocd namespaces
#   make rebuild   # down + up + forward + seed + test (full destructive cycle)

SHELL := /usr/bin/env bash
.DEFAULT_GOAL := help

# `uv run` ensures the venv exists and has the deps (PyYAML) from pyproject.toml before
# running. Override with e.g. `make seed PYTHON=python3` if you manage the env yourself.
PYTHON ?= uv run python
SEED    := manifests/datahub/seed_datahub.py

PF_SESSIONS := pf-argocd pf-keycloak pf-gms pf-frontend

.PHONY: help up down forward stop-forward seed brokering smoke integration test verify rebuild

help: ## Show this help
	@echo "Targets:"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
	  | sort \
	  | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

up: ## Bring up ArgoCD, Keycloak, DataHub (idempotent)
	./scripts/startup.sh

down: ## Force-clear the datahub/keycloak/argocd namespaces
	./scripts/tear-down.sh

forward: ## Open the four kubectl port-forwards in tmux
	./scripts/port-forward.sh

stop-forward: ## Kill the port-forward tmux sessions
	@for s in $(PF_SESSIONS); do \
	  tmux kill-session -t "$$s" 2>/dev/null && echo "    killed $$s" || true; \
	done

seed: ## Populate DataHub domains/products/datasets/policies (idempotent)
	$(PYTHON) $(SEED)

brokering: ## Apply Keycloak identity brokering to running realms
	./manifests/keycloak/apply-brokering.sh

smoke: ## Fast smoke tests (namespaces, workloads, HTTP endpoints)
	./tests/smoke.sh

integration: ## Full integration tests (seed idempotency, brokering, enforcement)
	$(PYTHON) tests/test_integration.py

test: smoke integration ## Run smoke + integration tests

verify: forward seed test ## Forward, seed, and test against a running cluster

rebuild: down up forward seed test ## Full destructive cycle: teardown -> startup -> seed -> test
