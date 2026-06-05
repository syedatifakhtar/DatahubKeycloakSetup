# DataHub + Keycloak Integration

This repository documents, step by step, how to set up [Keycloak](https://www.keycloak.org/)
as an OIDC (OpenID Connect) identity provider for [DataHub](https://datahubproject.io/),
enabling Single Sign-On (SSO) for the DataHub frontend.

## Goal

Replace DataHub's built-in username/password login with Keycloak-backed SSO, so that
users authenticate against Keycloak and DataHub trusts Keycloak-issued OIDC tokens.

> **Companion docs:** [Architecture.md](Architecture.md) describes the deployment
> topology, auth flows, and authorization model; [ADR.md](ADR.md) records the
> decisions behind this setup and the tradeoffs of the alternatives.

## Prerequisites

- macOS on Apple Silicon (this guide was written/tested on an arm64 Mac).
- [Homebrew](https://brew.sh/).
- Docker Desktop, with the VM memory raised to **at least 12 GB** (Settings -> Resources).
  The cluster below requests 12 GB, so the Docker VM must have that plus overhead.
- `kubectl` (bundled with Docker Desktop, or `brew install kubectl`).
- `make`, `helm`, `minikube`, `tmux`, and `jq` — the [`Makefile`](Makefile) and its
  scripts use them (`brew install make helm minikube tmux jq`). Steps 1–2 below also
  cover installing minikube/helm.
- [`uv`](https://docs.astral.sh/uv/) (`brew install uv`) — manages the Python environment
  for the seed script and integration tests. `make seed` / `make integration` run under
  `uv run`, which provisions a venv and the one Python dependency (PyYAML) from
  `pyproject.toml` automatically; no manual `pip install` needed.
- Admin access to configure both DataHub and Keycloak.

## Quick start

The whole stack is automated by the [`Makefile`](Makefile). Once you have a cluster
(steps 1–2 below), bring everything up and verify it with a handful of targets:

```bash
minikube start --driver=docker --memory=12288 --cpus=4   # provision the cluster (step 2)

make up        # install ArgoCD + Keycloak (operator, realms, brokering) + DataHub
make forward   # open the four port-forwards in tmux
make seed      # create domains, data products, datasets, and edit-only policies
make test      # smoke + integration tests (idempotency, brokering, enforcement)
```

Run `make help` to list every target:

| Target | Action |
| ------ | ------ |
| `make up` | Bring up ArgoCD, Keycloak, and DataHub (idempotent). |
| `make down` | Force-clear the `datahub` / `keycloak` / `argocd` namespaces. |
| `make forward` / `make stop-forward` | Open / kill the four `kubectl` port-forwards (tmux). |
| `make seed` | Populate DataHub domains, data products, datasets, and edit-only policies. |
| `make brokering` | Apply Keycloak identity brokering to already-running realms. |
| `make smoke` / `make integration` / `make test` | Run the smoke / integration / full test suites. |
| `make verify` | `forward` + `seed` + `test` against a running cluster. |
| `make rebuild` | Full destructive cycle: `down` → `up` → `forward` → `seed` → `test`. |

> **`make up` is idempotent in end-state** — re-running converges the cluster back to a
> healthy state without data loss (PVCs/secrets/realms persist). It is *not* a literal
> no-op: each `helm upgrade` rolls the DataHub GMS deployment and restarts the Bitnami
> Kafka pod. Because a `kubectl port-forward` to a service pins to one pod, re-run
> `make forward` after `make up` before hitting the HTTP endpoints.

The sections below walk through the same setup **manually**, explaining what each
target does under the hood and why.

## Setup in detail (manual walkthrough)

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
For local dev it serves plain HTTP and disables the operator's default Ingress
(we reach it via port-forward). It also pins the **frontchannel** hostname to
`http://localhost:8085` while leaving **backchannel** URLs dynamic
(`backchannelDynamic: true`) — see [step 9](#9-wire-datahub-to-keycloak-oidc-sso)
for why this split is what makes in-cluster SSO work:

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

### 9. Wire DataHub to Keycloak (OIDC SSO)

With both systems up, we make DataHub delegate login to Keycloak.

#### 9a. Realm + domain model

We model the requirements as **three separate Keycloak realms**:

| Realm                | Purpose                              | Group              | Sample user                       |
| -------------------- | ------------------------------------ | ------------------ | --------------------------------- |
| `datahub`            | Platform admins; hosts the OIDC client | `platform-admins`  | `pa-user` / `password`            |
| `datahub-marketing`  | Marketing domain                     | `Marketing`        | `mkt-user` / `password`           |
| `datahub-analytics`  | Analytics domain                     | `Analytics`        | `analytics-user` / `password`     |

> **Why separate realms?** Keycloak realms are fully isolated security domains
> (own users, groups, keys, clients). Modeling each business domain as its own
> realm mirrors a multi-tenant setup where domain teams are administered
> independently. **DataHub's OIDC client lives only in the `datahub` realm**, so
> every login flows through it. Domain-realm users (`mkt-user`, `analytics-user`)
> reach DataHub via Keycloak **identity brokering**: the `datahub` realm trusts each
> domain realm as an external OIDC IdP, and a hardcoded-group mapper drops the
> brokered user into the matching `Marketing` / `Analytics` group on login. That
> wiring — together with the DataHub Domains, data products, and per-domain access
> policies it feeds — is covered in
> [step 10](#10-domains-brokering-and-per-domain-access).

Apply the three realm imports (manifests in [`manifests/keycloak/`](manifests/keycloak/)):

```bash
kubectl apply -f manifests/keycloak/realm-datahub.yaml
kubectl apply -f manifests/keycloak/realm-marketing.yaml
kubectl apply -f manifests/keycloak/realm-analytics.yaml

# The operator runs a one-shot import Job per realm; wait for them to complete:
kubectl wait --for=condition=Complete job --all -n keycloak --timeout=180s
```

Each realm file defines a group and one sample user. The `datahub` realm
([`realm-datahub.yaml`](manifests/keycloak/realm-datahub.yaml)) additionally
defines the confidential OIDC **client** `datahub`:

- `redirectUris: http://localhost:9002/callback/oidc` — DataHub's OIDC callback.
- `webOrigins: http://localhost:9002` — CORS origin for the frontend.
- A `groups` **protocol mapper** (`oidc-group-membership-mapper`, `full.path=false`)
  that emits a bare-name `groups` claim into the ID/access/userinfo tokens, so
  DataHub can extract group membership.
- A dev-only static client secret that **must match** `AUTH_OIDC_CLIENT_SECRET`
  on the frontend.

#### 9b. The frontchannel / backchannel hostname split (why SSO works in-cluster)

DataHub's frontend fetches the OIDC **discovery document** *server-side* (pod →
Keycloak service), but the **browser** must be redirected to an endpoint it can
actually reach (`localhost:8085` via the port-forward). A single fixed hostname
can't satisfy both. The Keycloak CR solves this with hostname v2:

```yaml
hostname:
  hostname: http://localhost:8085   # frontchannel: issuer + authorization_endpoint
  backchannelDynamic: true          # backchannel: token/jwks/userinfo from request host
```

Result: the in-cluster discovery fetch returns `authorization_endpoint` and
`issuer` as `localhost:8085` (browser-reachable), while `token_endpoint`,
`jwks_uri`, and `userinfo_endpoint` resolve to `keycloak-service.keycloak:8080`
(pod-reachable). This avoids the classic OIDC **issuer mismatch** that breaks
SSO when an in-cluster service URL leaks into browser-facing redirects.

#### 9c. Configure the DataHub frontend

OIDC is configured through `datahub-frontend.extraEnvs` (the chart has no
dedicated OIDC block). Override values live in
[`manifests/datahub/oidc-values.yaml`](manifests/datahub/oidc-values.yaml):

| Env var                          | Value                                                                          |
| -------------------------------- | ------------------------------------------------------------------------------ |
| `AUTH_OIDC_ENABLED`              | `true`                                                                         |
| `AUTH_OIDC_CLIENT_ID`            | `datahub`                                                                      |
| `AUTH_OIDC_CLIENT_SECRET`        | (matches the realm client secret)                                              |
| `AUTH_OIDC_DISCOVERY_URI`        | `http://keycloak-service.keycloak:8080/realms/datahub/.well-known/openid-configuration` |
| `AUTH_OIDC_BASE_URL`             | `http://localhost:9002`                                                        |
| `AUTH_OIDC_EXTRACT_GROUPS_ENABLED` | `true` (JIT-create DataHub groups from the claim)                            |
| `AUTH_OIDC_GROUPS_CLAIM`         | `groups`                                                                       |

Discovery is fetched via the **in-cluster service** URL (so the pod can reach it);
thanks to the backchannel split, the browser-facing endpoints it returns still
point at `localhost:8085`.

Apply the override and roll the frontend:

```bash
helm upgrade datahub datahub/datahub -n datahub -f manifests/datahub/oidc-values.yaml
kubectl rollout status deployment/datahub-datahub-frontend -n datahub --timeout=180s
```

> **Note:** the `datahub` realm import must exist *before* the frontend boots,
> since the frontend fetches discovery on startup. If you applied the realm after
> the rollout, just restart the frontend: `kubectl rollout restart
> deployment/datahub-datahub-frontend -n datahub`.

#### 9d. Verify SSO end-to-end

`make smoke` automates these checks (realm discovery, frontend/GMS HTTP, and the
`/sso` → Keycloak redirect). To run them by hand:

```bash
# (re-establish port-forwards if any dropped)
kubectl port-forward service/keycloak-service        -n keycloak 8085:8080 --address 127.0.0.1 &
kubectl port-forward service/datahub-datahub-frontend -n datahub 9002:9002 --address 127.0.0.1 &

# 1. All three realms answer discovery:
for r in datahub datahub-marketing datahub-analytics; do
  curl -s -o /dev/null -w "realm $r: HTTP %{http_code}\n" \
    "http://localhost:8085/realms/$r/.well-known/openid-configuration"
done

# 2. /sso returns a 302 to the localhost:8085 authorization endpoint with client_id=datahub:
curl -s -o /dev/null -D - "http://localhost:9002/sso" | grep -i '^location'
```

Then open <http://localhost:9002> and click **Sign in with SSO** (or hit
<http://localhost:9002/sso> directly). You'll be redirected to the Keycloak login
page; sign in as `pa-user` / `password` and you'll land back in DataHub as a
JIT-provisioned user belonging to the `platform-admins` group.

### 10. Domains, brokering, and per-domain access

With SSO working for platform admins, we now (a) let the two domain realms' users
log into DataHub via **identity brokering**, (b) model the domains *inside* DataHub
with data products and sample datasets, and (c) enforce an **edit-only access model**
so each domain's users can edit only their own domain's assets, while platform admins
can edit everything.

#### 10a. Identity brokering (domain realms → `datahub` realm)

The `datahub` realm trusts each domain realm as an external OIDC IdP. Concretely:

- Each **domain realm** gets a confidential `broker-datahub` client whose redirect
  URI is the broker endpoint in the `datahub` realm
  (`http://localhost:8085/realms/datahub/broker/<alias>/endpoint`).
- The **`datahub` realm** gets two `oidc` **identity providers** (`datahub-marketing`,
  `datahub-analytics`) pointing at those clients, each with a
  **hardcoded-group IdP mapper** (`oidc-hardcoded-group-idp-mapper`) that assigns
  every brokered user to `/Marketing` or `/Analytics`. So the `groups` claim DataHub
  receives is the domain group, regardless of what the user's home realm contains.

The same **frontchannel / backchannel split** from [9b](#9b-the-frontchannel--backchannel-hostname-split-why-sso-works-in-cluster)
applies to the IdP config: `authorizationUrl` / `logoutUrl` use `localhost:8085`
(the browser is redirected there), while the backchannel `tokenUrl` / `jwksUrl` /
`userInfoUrl` use the in-cluster service `keycloak-service.keycloak:8080` (the
Keycloak pod calls these). `issuer` is the frontchannel value, so it matches the
token's `iss` even on backchannel calls.

There are two ways to apply this, depending on whether the realms already exist:

- **Fresh cluster (realms not yet imported):** brokering is baked into the realm
  manifests, so the [step 9a](#9a-realm--domain-model) apply already includes it.
  [`realm-datahub.yaml`](manifests/keycloak/realm-datahub.yaml) carries the
  `identityProviders` + `identityProviderMappers`; the two domain realms
  ([`realm-marketing.yaml`](manifests/keycloak/realm-marketing.yaml),
  [`realm-analytics.yaml`](manifests/keycloak/realm-analytics.yaml)) each carry the
  `broker-datahub` client.

- **Existing cluster (realms already imported):** the Keycloak Operator's
  `KeycloakRealmImport` imports a realm **only once** — re-applying a changed
  manifest is a no-op for an existing realm (the import Job will not re-run). To add
  brokering to already-running realms, run the idempotent admin-REST-API script
  (needs the Keycloak port-forward from [step 6](#6-access-keycloak-on-port-8085)):

  ```bash
  make brokering   # wraps: manifests/keycloak/apply-brokering.sh
  ```

  It reads the bootstrap admin from the `keycloak-initial-admin` secret and creates
  the `broker-datahub` client in each domain realm, the `Marketing` / `Analytics`
  groups in the `datahub` realm, the two IdP instances, and the hardcoded-group
  mappers — skipping anything that already exists.

After brokering, the DataHub login page shows **Marketing Domain** / **Analytics
Domain** buttons next to the username/password form. Signing in as `mkt-user` /
`password` routes through the Marketing realm and lands in DataHub as a
`Marketing`-group member.

#### 10b. DataHub domains, data products, and sample datasets

A single seed script provisions the DataHub-side objects from two declarative config
files — [`entities.yaml`](manifests/datahub/entities.yaml) (domains, groups, data
products, datasets) and [`policies.yaml`](manifests/datahub/policies.yaml) (the
edit-only access policies). Edit those to change the catalog; the script just applies
them. With the frontend (9002) and GMS (8090) port-forwards up (`make forward`), run:

```bash
make seed        # wraps: uv run python manifests/datahub/seed_datahub.py
```

It is idempotent (re-running skips anything that already exists). It logs in (default
`datahub` / `datahub`, override with `DATAHUB_FRONTEND` / `DATAHUB_GMS` / `DATAHUB_USER`
/ `DATAHUB_PASS`), mints a short-lived access token, and creates:

| Object        | What it makes                                                                                   |
| ------------- | ----------------------------------------------------------------------------------------------- |
| Domains (2)   | `Marketing`, `Analytics`                                                                        |
| Groups (3)    | `Marketing`, `Analytics`, `platform-admins` — names match the OIDC `groups` claims              |
| Data products | `campaign-performance`, `lead-funnel` (Marketing); `product-analytics`, `user-engagement` (Analytics) |
| Datasets (6)  | 3 Snowflake tables per domain, each assigned to its Domain and linked to a data product         |

Because the DataHub groups created here use the same names as the Keycloak group
claims, a brokered user's JIT-created group membership maps onto a real DataHub group
that the access policies below are bound to.

#### 10c. Edit-only per-domain access model

The requirement is that **domain users may edit only their own domain's entities**,
while **platform admins may edit all**. We keep DataHub's default *"all users can
**view** everything"* behavior and restrict only **edit**. The seed creates three
`METADATA` policies:

| Policy                              | Actor group       | Resources                | Privileges        |
| ----------------------------------- | ----------------- | ------------------------ | ----------------- |
| `Marketing - edit own domain`       | `Marketing`       | domain **= Marketing**   | edit set (below)  |
| `Analytics - edit own domain`       | `Analytics`       | domain **= Analytics**   | edit set (below)  |
| `Platform Admins - edit all domains`| `platform-admins` | **all resources**        | edit set (below)  |

The "edit set" is the `EDIT_ENTITY` umbrella plus the tag / glossary-term / owner /
docs / column / lineage privileges. This works as a *restriction* because **no
default policy grants entity edit to all users** — the only all-user policies that
ship are view / base-platform — so these three policies are what gate write access.

**Verified end-to-end** (all asserted by `make integration`):

- *Brokered group claim* — logging in through each domain realm yields
  `groups=['Marketing']` / `groups=['Analytics']` in the issued token.
- *Enforcement* — signing in as `mkt-user`, editing a **Marketing** dataset
  succeeds, while editing an **Analytics** dataset is rejected with
  *"Unauthorized to perform this action."* The reverse holds for `analytics-user`,
  and a `platform-admins` user can edit assets in both domains.

## Next steps

These were intentionally deferred:

- **Production hardening**: real TLS, a secrets manager for the client and broker
  secrets (instead of the dev-only static values), and proper hostnames/Ingress
  instead of port-forwards.
- **DataHub platform admin role**: the `platform-admins` group gets metadata-edit
  across all domains, but is not wired to DataHub's platform **Admin** role (manage
  users, policies, settings). Attach that if you want full administration via SSO.

## Port / endpoint summary

| Service          | Namespace | URL                          | Credentials                                  |
| ---------------- | --------- | ---------------------------- | -------------------------------------------- |
| ArgoCD           | argocd    | https://localhost:8084       | `admin` / see `argocd-initial-admin-secret`  |
| Keycloak (admin) | keycloak  | http://localhost:8085/admin/ | see `keycloak-initial-admin` secret          |
| DataHub GMS      | datahub   | http://localhost:8090/health | n/a (API)                                    |
| DataHub frontend | datahub   | http://localhost:9002        | `datahub` / `datahub` (local), or SSO below  |

### Keycloak SSO logins (DataHub frontend → `datahub` realm)

| Realm               | Sample user      | Password   | Group             |
| ------------------- | ---------------- | ---------- | ----------------- |
| `datahub`           | `pa-user`        | `password` | `platform-admins` |
| `datahub-marketing` | `mkt-user`       | `password` | `Marketing`       |
| `datahub-analytics` | `analytics-user` | `password` | `Analytics`       |

> All three realms can log into DataHub: `datahub` users authenticate directly, and
> the two domain realms are federated via identity brokering (see
> [step 10](#10-domains-brokering-and-per-domain-access)). Brokered users land in the
> matching `Marketing` / `Analytics` group and can edit only their own domain's assets.
>
> **Note:** all endpoints are exposed via `kubectl port-forward` (opened by
> `make forward`), which only lives as long as the command runs. Re-run `make forward`
> if a tunnel drops or after `make up` rolls a pod; stop them with `make stop-forward`.
> All passwords here are intentionally **dev-only** — do not reuse this setup in production.
