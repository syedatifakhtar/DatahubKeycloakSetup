#!/usr/bin/env bash
# Force-clear everything in the datahub, argocd, and keycloak namespaces.
#
# Deletes the Helm releases and the namespaces (which cascades to all pods, services,
# PVCs, secrets, etc). Keycloak's namespaced CRs are removed first so the operator can
# release their finalizers; any namespace that gets stuck Terminating has its finalizers
# force-cleared as a last resort.
#
# Cluster-scoped Keycloak CRDs are intentionally left in place (startup.sh re-applies them
# idempotently). Requires: kubectl, helm, jq. Best-effort throughout (never aborts early).
set -uo pipefail
cd "$(dirname "$0")/.."   # repo root (this script lives in scripts/)

NAMESPACES=(datahub keycloak argocd)

echo "==> helm uninstall (best effort)"
helm uninstall datahub       -n datahub  >/dev/null 2>&1 && echo "    - datahub"       || true
helm uninstall prerequisites -n datahub  >/dev/null 2>&1 && echo "    - prerequisites" || true
helm uninstall argocd        -n argocd   >/dev/null 2>&1 && echo "    - argocd"        || true

echo "==> deleting Keycloak custom resources (release finalizers)"
kubectl delete keycloakrealmimports.k8s.keycloak.org --all -n keycloak --ignore-not-found --timeout=60s 2>/dev/null || true
kubectl delete keycloaks.k8s.keycloak.org            --all -n keycloak --ignore-not-found --timeout=60s 2>/dev/null || true

echo "==> deleting namespaces"
for ns in "${NAMESPACES[@]}"; do
  kubectl delete namespace "$ns" --ignore-not-found --wait=false
done

echo "==> waiting for namespaces to terminate (force-clearing finalizers if stuck)"
for ns in "${NAMESPACES[@]}"; do
  for i in $(seq 1 24); do  # up to ~2 min per namespace
    if ! kubectl get namespace "$ns" >/dev/null 2>&1; then
      echo "    - $ns gone"
      break
    fi
    sleep 5
    # If still present after ~1 min, a finalizer is stuck — clear it.
    if [ "$i" -ge 12 ]; then
      echo "    - $ns stuck Terminating; clearing finalizers"
      kubectl get namespace "$ns" -o json 2>/dev/null \
        | jq 'del(.spec.finalizers)' \
        | kubectl replace --raw "/api/v1/namespaces/$ns/finalize" -f - >/dev/null 2>&1 || true
    fi
  done
done

echo "==> teardown done."
