#!/usr/bin/env bash
# Open the four kubectl port-forwards in detached tmux sessions (one per service).
# Idempotent: an existing session of the same name is killed and recreated.
#
#   pf-argocd    https://localhost:8084   ArgoCD UI
#   pf-keycloak  http://localhost:8085    Keycloak
#   pf-gms       http://localhost:8090    DataHub GMS
#   pf-frontend  http://localhost:9002    DataHub frontend
#
# Requires: kubectl, tmux. Stop them with `make stop-forward`.
#
# `kubectl port-forward service/...` pins to ONE backing pod, so a forward goes stale if
# that pod is replaced (e.g. after `make up` rolls the GMS deployment). Just re-run this
# script — it kills and recreates each session against the current pods.
set -uo pipefail

command -v tmux >/dev/null || { echo "ERROR: tmux not found"; exit 1; }

start_pf() {
  local name="$1" ns="$2" svc="$3" map="$4"
  tmux kill-session -t "$name" 2>/dev/null || true
  tmux new-session -d -s "$name" -n "$name" \
    "kubectl port-forward service/$svc -n $ns $map --address 127.0.0.1"
  echo "    $name -> svc/$svc ($map)"
}

echo "==> starting port-forwards in tmux"
start_pf pf-argocd   argocd   argocd-server            8084:443
start_pf pf-keycloak keycloak keycloak-service         8085:8080
start_pf pf-gms      datahub  datahub-datahub-gms      8090:8080
start_pf pf-frontend datahub  datahub-datahub-frontend 9002:9002

echo "==> done. List sessions with: tmux ls"
