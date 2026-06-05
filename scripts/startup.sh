#!/usr/bin/env bash
# Bring up ArgoCD, Keycloak, and DataHub on the current cluster.
#
# Idempotent in end-state: uses `helm upgrade --install` and `kubectl apply`, so re-running
# converges an already-running cluster back to the same healthy state without data loss
# (PVCs/secrets/realms are preserved). It is NOT a literal no-op, though — each `helm upgrade`
# re-renders the DataHub and prerequisites charts non-deterministically, so re-running rolls
# the GMS deployment and restarts the Bitnami Kafka controller. They converge back to Ready.
# NOTE: a GMS roll invalidates the `pf-gms` port-forward (it pins to one pod), so re-run
# `make forward` after `make up` before hitting the HTTP endpoints.
# Assumes a reachable cluster (e.g. `minikube start`) — it does NOT provision the cluster.
#
# Requires: kubectl, helm. Run from anywhere (it cd's to the repo root).
set -euo pipefail
cd "$(dirname "$0")/.."   # repo root (this script lives in scripts/)

KC_VER="${KC_VER:-26.6.3}"
KC_BASE="https://raw.githubusercontent.com/keycloak/keycloak-k8s-resources/${KC_VER}/kubernetes"

command -v kubectl >/dev/null || { echo "ERROR: kubectl not found"; exit 1; }
command -v helm    >/dev/null || { echo "ERROR: helm not found"; exit 1; }
kubectl cluster-info >/dev/null 2>&1 || { echo "ERROR: no reachable cluster (is minikube running?)"; exit 1; }

ns() { kubectl create namespace "$1" --dry-run=client -o yaml | kubectl apply -f - >/dev/null; }

echo "==> [1/3] ArgoCD"
helm repo add argo https://argoproj.github.io/argo-helm >/dev/null 2>&1 || true
helm repo update argo >/dev/null
helm upgrade --install argocd argo/argo-cd -n argocd --create-namespace >/dev/null
kubectl wait --for=condition=Available deployment/argocd-server -n argocd --timeout=300s

echo "==> [2/3] Keycloak"
ns keycloak
kubectl apply -f "${KC_BASE}/keycloaks.k8s.keycloak.org-v1.yml" >/dev/null
kubectl apply -f "${KC_BASE}/keycloakrealmimports.k8s.keycloak.org-v1.yml" >/dev/null
kubectl apply -n keycloak -f "${KC_BASE}/kubernetes.yml" >/dev/null
kubectl wait --for=condition=Available deployment/keycloak-operator -n keycloak --timeout=180s

kubectl apply -f manifests/keycloak/postgres.yaml >/dev/null
kubectl rollout status deployment/postgres-db -n keycloak --timeout=180s

kubectl apply -f manifests/keycloak/keycloak.yaml >/dev/null
echo "    waiting for the Keycloak StatefulSet to be created by the operator..."
for _ in $(seq 1 60); do
  kubectl get statefulset/keycloak -n keycloak >/dev/null 2>&1 && break || sleep 5
done
kubectl rollout status statefulset/keycloak -n keycloak --timeout=300s

kubectl apply -f manifests/keycloak/realm-datahub.yaml >/dev/null
kubectl apply -f manifests/keycloak/realm-marketing.yaml >/dev/null
kubectl apply -f manifests/keycloak/realm-analytics.yaml >/dev/null
for realm in datahub datahub-marketing datahub-analytics; do
  kubectl wait --for=condition=Done "keycloakrealmimport/$realm" -n keycloak --timeout=300s || true
done

echo "==> [3/3] DataHub"
ns datahub
kubectl create secret generic mysql-secrets -n datahub \
  --from-literal=mysql-root-password=datahub --from-literal=mysql-password=datahub \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl create secret generic neo4j-secrets -n datahub \
  --from-literal=neo4j-password=datahub --from-literal=NEO4J_AUTH=neo4j/datahub \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

helm repo add datahub https://helm.datahubproject.io/ >/dev/null 2>&1 || true
helm repo update datahub >/dev/null
helm upgrade --install prerequisites datahub/datahub-prerequisites -n datahub >/dev/null
helm upgrade --install datahub datahub/datahub -n datahub -f manifests/datahub/oidc-values.yaml >/dev/null
kubectl wait --for=condition=Available deployment/datahub-datahub-gms      -n datahub --timeout=600s
kubectl wait --for=condition=Available deployment/datahub-datahub-frontend -n datahub --timeout=300s

cat <<'EOF'

Startup complete. Next:
  make forward   # open port-forwards (tmux)
  make seed      # populate DataHub domains/products/datasets/policies
  make test      # verify
EOF
