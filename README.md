# DataHub + Keycloak Integration

This repository documents, step by step, how to set up [Keycloak](https://www.keycloak.org/)
as an OIDC (OpenID Connect) identity provider for [DataHub](https://datahubproject.io/),
enabling Single Sign-On (SSO) for the DataHub frontend.

## Goal

Replace DataHub's built-in username/password login with Keycloak-backed SSO, so that
users authenticate against Keycloak and DataHub trusts Keycloak-issued OIDC tokens.

## Prerequisites

- macOS on Apple Silicon (this guide was written/tested on an arm64 Mac).
- [Homebrew](https://brew.sh/).
- Docker Desktop, with the VM memory raised to **at least 12 GB** (Settings -> Resources).
  The cluster below requests 12 GB, so the Docker VM must have that plus overhead.
- `kubectl` (bundled with Docker Desktop, or `brew install kubectl`).
- Admin access to configure both DataHub and Keycloak.

## Setup Steps

### 1. Install minikube and helm

```bash
brew install minikube helm
```

### 2. Start a minikube cluster (12 GB / 4 CPU)

Using the Docker Desktop driver:

```bash
minikube start --driver=docker --memory=12288 --cpus=4
```

Verify the cluster is running and the resource limits were applied to the node
container (the `kubectl get node` capacity may report the full Docker VM size —
that is a kubelet display artifact; the real enforced limit is the cgroup below):

```bash
minikube status
docker inspect minikube --format 'Memory: {{.HostConfig.Memory}}  NanoCpus: {{.HostConfig.NanoCpus}}'
# Expect: Memory: 12884901888 (12 GB)  NanoCpus: 4000000000 (4 CPU)
```

### 3. Install ArgoCD via Helm

```bash
helm repo add argo https://argoproj.github.io/argo-helm
helm repo update argo
helm install argocd argo/argo-cd --namespace argocd --create-namespace

# Wait for the API server to become available:
kubectl wait --for=condition=Available deployment/argocd-server -n argocd --timeout=240s
kubectl get pods -n argocd
```

### 4. Access the ArgoCD UI on port 8084

Port-forward the ArgoCD server (serves HTTPS with a self-signed cert):

```bash
kubectl port-forward service/argocd-server -n argocd 8084:443 --address 127.0.0.1
```

Then open <https://localhost:8084> (accept the self-signed certificate warning).

Retrieve the initial `admin` password:

```bash
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath="{.data.password}" | base64 -d; echo
```

Log in with username `admin` and that password.

### 5. Deploy Keycloak via the Keycloak Operator

We use the **official Keycloak Operator** (`keycloak-k8s-resources`), *not* the Bitnami
image. The operator runs Keycloak in production mode, which needs an external database,
so we also deploy a small PostgreSQL instance.

**5a. Install the CRDs and operator** (into the `keycloak` namespace):

```bash
KC_VER=26.6.3
BASE="https://raw.githubusercontent.com/keycloak/keycloak-k8s-resources/${KC_VER}/kubernetes"

kubectl create namespace keycloak
kubectl apply -f "${BASE}/keycloaks.k8s.keycloak.org-v1.yml"
kubectl apply -f "${BASE}/keycloakrealmimports.k8s.keycloak.org-v1.yml"
kubectl apply -n keycloak -f "${BASE}/kubernetes.yml"

kubectl wait --for=condition=Available deployment/keycloak-operator -n keycloak --timeout=120s
```

**5b. Deploy PostgreSQL** for Keycloak (manifest: [`manifests/keycloak/postgres.yaml`](manifests/keycloak/postgres.yaml)):

```bash
kubectl apply -f manifests/keycloak/postgres.yaml
kubectl rollout status deployment/postgres-db -n keycloak --timeout=180s
```

**5c. Create the Keycloak instance** (manifest: [`manifests/keycloak/keycloak.yaml`](manifests/keycloak/keycloak.yaml)).
For local dev it serves plain HTTP, relaxes `hostname.strict`, and disables the
operator's default Ingress (we reach it via port-forward):

```bash
kubectl apply -f manifests/keycloak/keycloak.yaml
kubectl rollout status statefulset/keycloak -n keycloak --timeout=300s
```

### 6. Access Keycloak on port 8085

```bash
kubectl port-forward service/keycloak-service -n keycloak 8085:8080 --address 127.0.0.1
```

Open <http://localhost:8085/admin/> for the admin console. The operator generates a
temporary bootstrap admin in the `keycloak-initial-admin` secret:

```bash
echo "user: $(kubectl get secret keycloak-initial-admin -n keycloak -o jsonpath='{.data.username}' | base64 -d)"
echo "pass: $(kubectl get secret keycloak-initial-admin -n keycloak -o jsonpath='{.data.password}' | base64 -d)"
```

### 7. Deploy DataHub

DataHub is installed in the `datahub` namespace via its two Helm charts. The
prerequisites chart ships single-node-friendly defaults (OpenSearch 1 replica,
single-pod KRaft Kafka, MySQL; Elasticsearch/Neo4j/Postgres disabled).

**7a. Create the required secrets** (per the DataHub quickstart) **before** installing,
or the MySQL pod fails with `CreateContainerConfigError`:

```bash
kubectl create namespace datahub
kubectl create secret generic mysql-secrets -n datahub \
  --from-literal=mysql-root-password=datahub --from-literal=mysql-password=datahub
kubectl create secret generic neo4j-secrets -n datahub \
  --from-literal=neo4j-password=datahub --from-literal=NEO4J_AUTH=neo4j/datahub
```

**7b. Install the prerequisites** (Kafka, OpenSearch, MySQL):

```bash
helm repo add datahub https://helm.datahubproject.io/
helm repo update datahub
helm install prerequisites datahub/datahub-prerequisites --namespace datahub
kubectl wait --for=condition=ready pod --all -n datahub --timeout=360s
```

**7c. Install DataHub** (GMS, frontend, setup + system-update jobs):

```bash
helm install datahub datahub/datahub --namespace datahub
kubectl wait --for=condition=Available deployment/datahub-datahub-gms      -n datahub --timeout=360s
kubectl wait --for=condition=Available deployment/datahub-datahub-frontend -n datahub --timeout=180s
```

### 8. Access DataHub — GMS on 8090, frontend on 9002

```bash
kubectl port-forward service/datahub-datahub-gms      -n datahub 8090:8080 --address 127.0.0.1
kubectl port-forward service/datahub-datahub-frontend -n datahub 9002:9002 --address 127.0.0.1
```

- GMS health: <http://localhost:8090/health>
- Frontend UI: <http://localhost:9002> (default login `datahub` / `datahub`)

## Port / endpoint summary

| Service          | Namespace | URL                          | Credentials                                  |
| ---------------- | --------- | ---------------------------- | -------------------------------------------- |
| ArgoCD           | argocd    | https://localhost:8084       | `admin` / see `argocd-initial-admin-secret`  |
| Keycloak (admin) | keycloak  | http://localhost:8085/admin/ | see `keycloak-initial-admin` secret          |
| DataHub GMS      | datahub   | http://localhost:8090/health | n/a (API)                                    |
| DataHub frontend | datahub   | http://localhost:9002        | `datahub` / `datahub`                        |

> **Note:** all four endpoints are exposed via `kubectl port-forward`, which only lives
> as long as the command runs. Re-run the relevant `port-forward` command if a tunnel drops.

<!-- Next: integrate DataHub with Keycloak (OIDC SSO). -->
