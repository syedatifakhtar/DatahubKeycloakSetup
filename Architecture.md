# Architecture — DataHub + Keycloak SSO

This document describes the architecture of the DataHub + Keycloak integration: the
deployment topology, how authentication flows between the two systems, and how
authorization (domains, groups, policies) is modeled. For step-by-step setup see
[README.md](README.md); for the reasoning behind the choices see [ADR.md](ADR.md).

## 1. Scope and goals

- Run **DataHub** (a metadata platform) and **Keycloak** (an OIDC identity provider)
  on a single-node Kubernetes cluster (minikube).
- Replace DataHub's native username/password login with **Keycloak-backed SSO**.
- Model two business **domains** (Marketing, Analytics) as isolated Keycloak realms,
  federated into a central `datahub` realm via **identity brokering**.
- Enforce an **edit-only per-domain access model** inside DataHub: everyone can view
  all metadata; a user can only *edit* assets in their own domain; platform admins
  can edit everything.

## 2. Deployment topology

Everything runs in one minikube cluster (12 GB / 4 CPU, Docker driver), split across
three namespaces. Browser access is via `kubectl port-forward` tunnels.

```mermaid
flowchart TB
  browser["Browser / CLI<br/>(localhost)"]

  subgraph cluster["minikube cluster"]
    subgraph argocd["ns: argocd"]
      argo["argocd-server<br/>(GitOps UI, available)"]
    end

    subgraph kc["ns: keycloak"]
      kcop["keycloak-operator"]
      kcsts["Keycloak (StatefulSet, 1)<br/>prod mode, HTTP"]
      kcsvc["keycloak-service:8080"]
      pg[("postgres-db<br/>+ PVC")]
      kcsts --> kcsvc
      kcsts --> pg
      kcop -. reconciles .-> kcsts
    end

    subgraph dh["ns: datahub"]
      fe["datahub-frontend:9002<br/>(Play, OIDC client)"]
      gms["datahub-gms:8080<br/>(metadata service + API)"]
      kafka["Kafka (KRaft)"]
      os["OpenSearch"]
      mysql[("MySQL")]
      fe --> gms
      gms --> kafka
      gms --> os
      gms --> mysql
    end
  end

  browser -- ":8085 → 8080" --> kcsvc
  browser -- ":9002" --> fe
  browser -- ":8090 → 8080" --> gms
  browser -- ":8084 → 443" --> argo
  fe -- "OIDC discovery / token<br/>(backchannel, in-cluster)" --> kcsvc
```

### Component inventory

| Namespace | Workload            | Role                                                                 |
| --------- | ------------------- | -------------------------------------------------------------------- |
| `argocd`  | `argocd-server`     | GitOps control plane (installed; manifests currently applied directly via `kubectl`/`helm`) |
| `keycloak`| `keycloak-operator` | Reconciles the `Keycloak` and `KeycloakRealmImport` custom resources |
| `keycloak`| `keycloak` (STS)    | Keycloak server, production mode over HTTP, 1 instance               |
| `keycloak`| `postgres-db`       | Keycloak's persistent datastore (realms, users, sessions)            |
| `datahub` | `datahub-frontend`  | React UI + Play server; the **OIDC relying party**                   |
| `datahub` | `datahub-gms`       | Generalized Metadata Service: entity store, GraphQL, OpenAPI, policy engine |
| `datahub` | Kafka / OpenSearch / MySQL | Event log, search/graph index, primary aspect store           |

## 3. Keycloak architecture

### 3.1 Operator + custom resources

Keycloak is deployed through the **official Keycloak Operator**, which watches two CRDs:

- **`Keycloak`** ([keycloak.yaml](manifests/keycloak/keycloak.yaml)) — declares the
  server: 1 instance, Postgres connection, HTTP enabled, no Ingress, and the hostname
  config below. The operator runs Keycloak in **production mode**, which is why a real
  database (Postgres) is required rather than the dev-mode in-memory H2.
- **`KeycloakRealmImport`** (one per realm) — each triggers a one-shot Job that imports
  a realm definition into the running server.

Postgres ([postgres.yaml](manifests/keycloak/postgres.yaml)) is a plain Deployment +
PVC + Secret, dedicated to Keycloak.

### 3.2 Realm topology

Three fully isolated realms model a multi-tenant domain setup:

```mermaid
flowchart LR
  subgraph datahub_realm["realm: datahub (central)"]
    dclient["client: datahub<br/>(confidential, OIDC RP)"]
    gmap["protocol mapper:<br/>groups claim"]
    idp_m["IdP: datahub-marketing"]
    idp_a["IdP: datahub-analytics"]
    hg_m["mapper → /Marketing"]
    hg_a["mapper → /Analytics"]
    pa["group: platform-admins<br/>user: pa-user"]
    idp_m --> hg_m
    idp_a --> hg_a
  end

  subgraph mkt_realm["realm: datahub-marketing"]
    bm["client: broker-datahub"]
    mu["group: Marketing<br/>user: mkt-user"]
  end

  subgraph ana_realm["realm: datahub-analytics"]
    ba["client: broker-datahub"]
    au["group: Analytics<br/>user: analytics-user"]
  end

  idp_m -- "brokers via" --> bm
  idp_a -- "brokers via" --> ba
  dclient -- "issues tokens to" --> DataHub[("DataHub frontend")]
```

- **`datahub`** — the only realm DataHub authenticates against. Holds the confidential
  `datahub` OIDC client, a `groups` protocol mapper (`oidc-group-membership-mapper`,
  `full.path=false`) that emits bare group names, the two brokering IdPs, and the
  `platform-admins` group.
- **`datahub-marketing`** / **`datahub-analytics`** — domain realms. Each owns its users
  and a `Marketing` / `Analytics` group, plus a confidential `broker-datahub` client the
  central realm uses to broker logins.

### 3.3 Identity brokering

Domain-realm users never talk to DataHub's client directly. Instead, the `datahub` realm
registers each domain realm as an **external OIDC identity provider**. On a brokered
login, a **hardcoded-group IdP mapper** (`oidc-hardcoded-group-idp-mapper`) assigns the
federated user to `/Marketing` or `/Analytics` in the `datahub` realm. As a result, the
`groups` claim DataHub finally receives is always the domain group — independent of what
groups exist in the user's home realm.

### 3.4 Frontchannel / backchannel hostname split

A single hostname can't serve both the browser and in-cluster pods, so the `Keycloak` CR
splits them:

| Channel       | Used by                          | Resolves to                          | Endpoints                         |
| ------------- | -------------------------------- | ------------------------------------ | --------------------------------- |
| Frontchannel  | the **browser** (via redirect)   | `http://localhost:8085` (fixed)      | `issuer`, `authorization_endpoint`, `logout` |
| Backchannel   | the **DataHub pod** (server-side)| `keycloak-service.keycloak:8080` (from request host) | `token`, `jwks`, `userinfo` |

`hostname.hostname: http://localhost:8085` pins the frontchannel; `backchannelDynamic: true`
lets backchannel URLs follow the request host. The token `issuer` is the frontchannel
value, so it still matches on backchannel calls — avoiding the classic OIDC issuer
mismatch.

## 4. DataHub architecture

DataHub is installed from two Helm charts in the `datahub` namespace:

- **`datahub-prerequisites`** — Kafka (single-pod KRaft), OpenSearch (1 replica), MySQL.
  Elasticsearch/Neo4j/Postgres variants are disabled for a single-node footprint.
- **`datahub`** — the application: **GMS**, **frontend**, plus `setup`/`system-update`
  jobs that bootstrap indices and default policies.

Roles:

- **GMS (Generalized Metadata Service)** — the core: stores entity *aspects* in MySQL,
  indexes them into OpenSearch for search + lineage graph, streams changes through Kafka,
  and exposes both the GraphQL resolver layer and the OpenAPI v3 ingestion API. It also
  hosts the **policy engine** that authorizes every read/write
  (`METADATA_SERVICE_AUTH_ENABLED=true`, `REST_API_AUTHORIZATION_ENABLED=true`).
- **Frontend** — serves the React UI and acts as the **OIDC relying party**. It performs
  the login handshake with Keycloak, manages the browser session, and proxies GraphQL to
  GMS. OIDC is configured entirely through `datahub-frontend.extraEnvs`
  ([oidc-values.yaml](manifests/datahub/oidc-values.yaml)).

## 5. Authentication architecture

### 5.1 Direct SSO (platform admin, `datahub` realm)

```mermaid
sequenceDiagram
  participant B as Browser
  participant FE as DataHub frontend
  participant KC as Keycloak (datahub realm)
  B->>FE: GET /sso
  FE-->>B: 302 → localhost:8085 /auth (frontchannel)
  B->>KC: login (pa-user / password)
  KC-->>B: 302 → /callback/oidc?code=...
  B->>FE: GET /callback/oidc?code=...
  FE->>KC: token exchange (backchannel, in-cluster svc)
  KC-->>FE: id_token (groups=[platform-admins])
  FE->>FE: JIT-provision user + groups, set session cookie
  FE-->>B: 302 → / (logged in)
```

### 5.2 Brokered SSO (domain user)

```mermaid
sequenceDiagram
  participant B as Browser
  participant FE as DataHub frontend
  participant KC as datahub realm
  participant SRC as domain realm (e.g. marketing)
  B->>FE: GET /sso
  FE-->>B: 302 → datahub realm login page
  B->>KC: click "Marketing Domain"
  KC-->>B: 302 → marketing realm login
  B->>SRC: login (mkt-user / password)
  SRC-->>KC: brokered code → broker endpoint
  KC->>KC: hardcoded-group mapper → add to /Marketing
  KC-->>B: 302 → DataHub /callback/oidc?code=...
  B->>FE: GET /callback/oidc?code=...
  FE->>KC: token exchange (backchannel)
  KC-->>FE: id_token (groups=[Marketing])
  FE->>FE: JIT user + Marketing group, set session
  FE-->>B: logged in as Marketing member
```

### 5.3 Token & session model

- **Browser ↔ frontend:** a Play session cookie (`PLAY_SESSION` / `actor`) carries the
  authenticated actor after login. GraphQL calls from the UI ride this cookie.
- **Frontend ↔ GMS / programmatic ↔ GMS:** a DataHub **personal access token** (PAT),
  minted via the `createAccessToken` GraphQL mutation, is sent as a `Bearer` token to
  GMS OpenAPI/REST endpoints (which reject unauthenticated writes).

## 6. Authorization & metadata model

### 6.1 Entities and URNs

The seed script ([seed_datahub.py](manifests/datahub/seed_datahub.py)) provisions a small
domain-scoped graph using deterministic URNs:

| Entity        | URN pattern                                                        | Examples                          |
| ------------- | ------------------------------------------------------------------ | --------------------------------- |
| Domain        | `urn:li:domain:<id>`                                               | `marketing`, `analytics`          |
| Data product  | `urn:li:dataProduct:<id>`                                          | `campaign-performance`, `lead-funnel` |
| Dataset       | `urn:li:dataset:(urn:li:dataPlatform:snowflake,<table>,PROD)`      | `marketing_db.campaigns`          |
| Group         | `urn:li:corpGroup:<name>`                                          | `Marketing`, `platform-admins`    |

Each dataset is assigned to a Domain and linked to a data product; data products are
nested under their domain.

### 6.2 JIT provisioning + group sync

The frontend runs with `AUTH_OIDC_EXTRACT_GROUPS_ENABLED=true` and
`AUTH_OIDC_GROUPS_CLAIM=groups`. On first login it **just-in-time creates** the user and
any groups named in the `groups` claim, and syncs membership on every login. Because the
seed pre-creates DataHub groups with the *same names* as the Keycloak group claims
(`Marketing`, `Analytics`, `platform-admins`), a brokered user's JIT membership lands in
the exact group the access policies are bound to.

### 6.3 Edit-only access model

```mermaid
flowchart TB
  subgraph defaults["Default (ships with DataHub) — kept"]
    v1["All Users → VIEW all entities"]
  end
  subgraph seeded["Seeded METADATA policies"]
    p1["Marketing group → EDIT where domain = Marketing"]
    p2["Analytics group → EDIT where domain = Analytics"]
    p3["platform-admins group → EDIT all resources"]
  end
```

The model keeps DataHub's default "all users can **view** everything" and restricts only
**edit**. The three seeded policies grant the *edit set* — `EDIT_ENTITY` (umbrella) plus
tag / glossary-term / owner / docs / column / lineage privileges — to a group, scoped by a
**domain resource filter** (`field: DOMAIN, condition: EQUALS`) for the two domain groups,
and `allResources: true` for platform admins. This is an effective restriction because no
default policy grants entity *edit* to all users (the only all-user policies are
view / base-platform).

**Net effect:** a Marketing user can edit Marketing assets, is denied on Analytics assets
(`Unauthorized to perform this action`), and vice-versa; platform admins edit both.

## 7. Network & access

| Service          | In-cluster                       | Local (port-forward) |
| ---------------- | -------------------------------- | -------------------- |
| Keycloak         | `keycloak-service.keycloak:8080` | `localhost:8085`     |
| DataHub frontend | `datahub-datahub-frontend:9002`  | `localhost:9002`     |
| DataHub GMS      | `datahub-datahub-gms:8080`       | `localhost:8090`     |
| ArgoCD           | `argocd-server:443`              | `localhost:8084`     |

All external access is via `kubectl port-forward`; there is no Ingress or LoadBalancer.

## 8. Security posture (dev-only)

This is a local development stack and is **not** production-hardened:

- All traffic is plain **HTTP**; no TLS anywhere.
- Client/broker secrets and DB passwords are **static values committed in manifests**.
- Keycloak uses the operator's bootstrap admin; DataHub keeps its native `datahub`
  superuser alongside SSO.
- Access depends on port-forwards rather than authenticated ingress.

See [ADR.md](ADR.md) for the tradeoffs behind each of these and a path to hardening.
