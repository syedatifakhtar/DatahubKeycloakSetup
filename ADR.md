# Architecture Decision Record — DataHub + Keycloak SSO

This single record captures the significant decisions made while building the
DataHub + Keycloak SSO integration, the alternatives that were weighed, and the
tradeoffs of each. It complements [Architecture.md](Architecture.md) (what was built)
and [README.md](README.md) (how to build it).

Each decision below uses: **Context → Decision → Alternatives & tradeoffs →
Consequences**. Status is one of `Accepted`, `Accepted (dev-only)`, or `Superseded`.

> **Overarching constraint:** this is a *local, single-node dev environment*. Several
> decisions optimize for "fast to stand up and understand on one laptop" over
> production-grade security and HA. Those are marked **Accepted (dev-only)** and the
> production alternative is named.

---

## Decision 1 — Kubernetes (minikube) + Helm/Operator over docker-compose

**Status:** Accepted

**Context.** DataHub ships a one-command `docker-compose` quickstart. We instead run
everything on minikube with Helm charts and a Kubernetes operator.

**Decision.** Deploy on minikube; install components via Helm (ArgoCD, DataHub) and a
CRD-based operator (Keycloak).

**Alternatives & tradeoffs.**

| Option                         | Pros                                                              | Cons                                                                 |
| ------------------------------ | ----------------------------------------------------------------- | -------------------------------------------------------------------- |
| **K8s + Helm/Operator (chosen)** | Mirrors real production topology; namespaces, secrets, services, operators behave as they would in a cluster; reusable manifests | Heavier (12 GB VM); more moving parts; slower cold start             |
| docker-compose quickstart      | Trivial to start; low resource use                                | Diverges from prod; no operator/CRD semantics; harder to model in-cluster networking (the frontchannel/backchannel split below would not surface) |

**Consequences.** Higher resource floor and setup complexity, but the integration
exercises realistic cluster networking — which is exactly what made the hostname split
(Decision 6) necessary and visible.

---

## Decision 2 — Official Keycloak Operator over the Bitnami chart

**Status:** Accepted

**Context.** Keycloak can be deployed via the Bitnami Helm chart, a hand-rolled
Deployment, or the official Keycloak Operator + CRDs.

**Decision.** Use the official **Keycloak Operator** with `Keycloak` and
`KeycloakRealmImport` custom resources.

**Alternatives & tradeoffs.**

| Option                  | Pros                                                                 | Cons                                                                          |
| ----------------------- | -------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| **Operator (chosen)**   | First-party, tracks Keycloak releases; declarative realm import CRD; production-mode defaults | Runs production mode → *requires* an external DB (Decision 3); realm import is **one-shot** (Decision 8) |
| Bitnami Helm chart      | Familiar Helm UX; many knobs                                         | Third-party packaging lag; less aligned with upstream production guidance     |
| Raw Deployment          | Full control                                                         | Reinvents HA, DB wiring, realm bootstrap by hand                              |

**Consequences.** We inherit production-mode semantics (good for realism) but also the
operator's two sharp edges: the mandatory database and the import-once behavior, both
addressed below.

---

## Decision 3 — External PostgreSQL for Keycloak over in-memory H2

**Status:** Accepted

**Context.** The operator runs Keycloak in production mode, which does not allow the
dev-mode embedded H2 database.

**Decision.** Deploy a dedicated PostgreSQL (Deployment + PVC + Secret) for Keycloak.

**Alternatives & tradeoffs.**

| Option                   | Pros                                              | Cons                                            |
| ------------------------ | ------------------------------------------------- | ----------------------------------------------- |
| **Dedicated Postgres (chosen)** | Persists realms/users/sessions across restarts; production-representative | One more workload + PVC to manage               |
| Dev-mode H2              | Zero extra infra                                  | Not supported in operator production mode; data lost on restart |
| Reuse DataHub's MySQL    | Fewer databases                                   | Couples two systems' lifecycles; cross-namespace data dependency |

**Consequences.** Realm state survives pod restarts (important, given import is one-shot —
Decision 8). Cost is a single small stateful workload.

---

## Decision 4 — Three isolated realms over one realm with groups

**Status:** Accepted

**Context.** The two business domains (Marketing, Analytics) plus platform admins could be
modeled inside one realm using groups, or as separate realms.

**Decision.** Model **each domain as its own realm** (`datahub-marketing`,
`datahub-analytics`) plus a central `datahub` realm.

**Alternatives & tradeoffs.**

| Option                       | Pros                                                                              | Cons                                                                 |
| ---------------------------- | --------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| **Separate realms (chosen)** | True tenant isolation (own users, keys, admins); mirrors federated/multi-tenant orgs; lets us demonstrate identity brokering | More config; cross-realm login *requires* brokering (Decision 5); duplicated client/group setup |
| Single realm + groups        | Simplest; one login page; one set of clients                                      | No security isolation between domains; doesn't reflect independently-administered teams; nothing to broker |

**Consequences.** This is the central modeling choice — it buys realistic isolation but
forces the brokering machinery in Decisions 5/7 and the hostname split in Decision 6.

---

## Decision 5 — Identity brokering over per-realm OIDC clients in DataHub

**Status:** Accepted

**Context.** With domains in separate realms (Decision 4), their users still need to reach
DataHub, whose OIDC client lives only in the `datahub` realm.

**Decision.** Register each domain realm as an **external OIDC IdP of the `datahub`
realm** (identity brokering). DataHub always talks to one client in one realm.

**Alternatives & tradeoffs.**

| Option                          | Pros                                                                 | Cons                                                                       |
| ------------------------------- | -------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| **Brokering (chosen)**          | DataHub stays single-IdP/single-client; one discovery URI; brokered users land in the central realm where mapping/policy live | Extra IdP + client + mapper per domain; an additional redirect hop; first-broker-login flow to manage |
| One OIDC connection per realm in DataHub | No Keycloak brokering needed                                       | DataHub frontend supports essentially one OIDC provider cleanly; multiple realms would mean multiple clients/configs and a messy login UX |
| Keycloak `realm` per-request    | —                                                                    | DataHub can't switch issuer per user; issuer is fixed at config time       |

**Consequences.** DataHub configuration stays trivially simple (one realm, one client),
at the cost of brokering setup in Keycloak and one more redirect in the login flow.

---

## Decision 6 — Frontchannel/backchannel hostname split over a single hostname

**Status:** Accepted

**Context.** The browser must be redirected to a host it can reach (`localhost:8085` via
port-forward), but the DataHub *pod* fetches OIDC discovery/token server-side and can only
reach the in-cluster service (`keycloak-service.keycloak:8080`). A single fixed hostname
satisfies exactly one of them.

**Decision.** Set `hostname.hostname: http://localhost:8085` (frontchannel) **and**
`backchannelDynamic: true` (backchannel follows the request host).

**Alternatives & tradeoffs.**

| Option                            | Pros                                                        | Cons                                                                         |
| --------------------------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------- |
| **Front/back split (chosen)**     | Browser gets `localhost:8085`; pod gets the cluster service; `issuer` stays consistent → no issuer mismatch | Requires understanding Keycloak hostname v2 semantics; subtle to debug       |
| Single hostname = `localhost:8085`| Browser works                                               | Pod can't resolve `localhost:8085`; discovery/token fetch fails              |
| Single hostname = cluster service | Pod works                                                   | Browser can't resolve the in-cluster DNS; redirect to authorize fails        |
| NodePort/Ingress with shared DNS  | One URL for both                                            | Extra ingress + DNS/hosts setup; heavier for a laptop dev loop               |

**Consequences.** SSO works in-cluster with only port-forwards. This is the single most
important *technical* decision; it directly resolves the OIDC issuer-mismatch failure
mode. The same split is reused for the brokering IdP URLs.

---

## Decision 7 — Hardcoded-group IdP mapper over claim pass-through

**Status:** Accepted

**Context.** Brokered users arrive from a domain realm; DataHub authorization is bound to
groups in the central realm. We must decide what determines a brokered user's group.

**Decision.** Attach a **hardcoded-group IdP mapper** (`oidc-hardcoded-group-idp-mapper`)
to each brokering IdP, forcing every user from that IdP into `/Marketing` or `/Analytics`.

**Alternatives & tradeoffs.**

| Option                              | Pros                                                                  | Cons                                                                    |
| ----------------------------------- | --------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| **Hardcoded-group mapper (chosen)** | Group is a property of *which realm you came through*, not of source data; can't be spoofed by a source-realm claim; trivially correct demo | Coarse — every user of a domain realm gets the same group; no per-user nuance |
| Claim/attribute pass-through        | Honors fine-grained source-realm groups                               | Trusts the source realm's `groups` claim; more config; source realms would each need a groups mapper |
| Sync by username/email mapping      | Per-user control                                                      | Manual, brittle, doesn't scale                                          |

**Consequences.** Domain membership is guaranteed and tamper-resistant for the demo. If
domains later need sub-groups, this would move to attribute import (Superseded).

---

## Decision 8 — Declarative realm manifests **plus** an apply-brokering script

**Status:** Accepted

**Context.** `KeycloakRealmImport` imports a realm **only once**; re-applying a changed
manifest is a no-op on an already-imported realm (the import Job won't re-run). Brokering
config was added after the realms already existed on the running cluster.

**Decision.** Keep the full config **declaratively in the realm manifests** (correct for a
fresh cluster) *and* provide [`apply-brokering.sh`](manifests/keycloak/apply-brokering.sh),
an idempotent Admin REST API script that adds brokering to **already-running** realms.

**Alternatives & tradeoffs.**

| Option                                  | Pros                                                            | Cons                                                                |
| --------------------------------------- | -------------------------------------------------------------- | ------------------------------------------------------------------- |
| **Manifests + REST script (chosen)**    | Fresh installs stay fully declarative; existing clusters get an idempotent upgrade path; documents the operator limitation explicitly | Two sources of truth to keep in sync; the script duplicates the manifest's intent |
| Manifests only                          | Single source of truth                                         | Can't update an existing realm; would require deleting/recreating the realm (destroys users/sessions) |
| Delete + re-import realm                | Pure declarative                                               | Destructive: wipes federated links, users, sessions                 |
| Terraform Keycloak provider             | Proper idempotent reconcile of realm config                    | New tool/dependency; overkill for this scope                        |

**Consequences.** Both onboarding paths work. The cost is a documented dual-source: the
`.sh` and the YAML must be kept consistent (they share the same secrets and aliases).

---

## Decision 9 — DataHub OIDC via `extraEnvs` over forking the chart

**Status:** Accepted

**Context.** The DataHub Helm chart has no dedicated OIDC block; OIDC is driven by
`AUTH_OIDC_*` environment variables on the frontend.

**Decision.** Supply OIDC config as a values override
([oidc-values.yaml](manifests/datahub/oidc-values.yaml)) injecting
`datahub-frontend.extraEnvs`, applied with `helm upgrade`.

**Alternatives & tradeoffs.**

| Option                       | Pros                                                        | Cons                                            |
| ---------------------------- | ----------------------------------------------------------- | ----------------------------------------------- |
| **`extraEnvs` values (chosen)** | No fork; upgrade-safe; config lives in one small file        | Secret sits in plaintext values (Decision 14)   |
| Fork/patch the chart         | Arbitrary control                                           | Maintenance burden; diverges from upstream      |
| Raw env on the Deployment    | Quick                                                       | Lost on next `helm upgrade`; not declarative    |

**Consequences.** Clean, upgrade-safe configuration in a single reviewable file.

---

## Decision 10 — Edit-only restriction over global default-deny

**Status:** Accepted

**Context.** The requirement is "users only have access to entities in their own domain."
That can mean restricting *all* access (view + edit) or only *edit*. DataHub ships
permissive defaults (all users can view everything).

**Decision.** Keep the global **view** defaults; restrict only **edit**, per domain, via
three seeded `METADATA` policies bound to groups.

**Alternatives & tradeoffs.**

| Option                       | Pros                                                                       | Cons                                                                    |
| ---------------------------- | -------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| **Edit-only restriction (chosen)** | Preserves DataHub's value as a *discovery* catalog (cross-domain visibility); minimal, surgical policy change; low blast radius | Other domains' metadata is still readable — not a confidentiality boundary |
| Full default-deny + per-domain view + edit | True isolation incl. visibility                                  | Must disable/replace the shipped all-user view policies → large blast radius; easy to lock everyone out; over-scoped for the stated need |
| Ownership-based edit         | No domain wiring                                                           | Requires per-asset ownership upkeep; doesn't express "domain team"      |

**Consequences.** Matches the common catalog pattern (discover broadly, edit narrowly).
If confidentiality between domains is later required, this is **Superseded** by a
view-restricting model.

---

## Decision 11 — Group-bound, domain-scoped policies over per-user grants

**Status:** Accepted

**Context.** Edit access must follow domain membership, which arrives via the OIDC
`groups` claim and JIT provisioning.

**Decision.** Bind each policy to a **group** (`urn:li:corpGroup:<Domain>`) and scope it
with a **domain resource filter** (`field: DOMAIN, condition: EQUALS`); platform admins get
`allResources: true`.

**Alternatives & tradeoffs.**

| Option                         | Pros                                                                   | Cons                                                          |
| ------------------------------ | ---------------------------------------------------------------------- | ------------------------------------------------------------- |
| **Group + domain filter (chosen)** | Membership flows automatically from the IdP claim; one policy covers a whole domain; new assets in a domain are auto-covered | Depends on group names matching across Keycloak ↔ DataHub (handled by seeding identical names) |
| Per-user policies              | Explicit                                                               | Doesn't scale; breaks with JIT users; manual upkeep          |
| Tag/term-scoped policies       | Flexible cross-cutting grants                                          | Requires tagging discipline on every asset                   |

**Consequences.** Authorization is fully driven by realm membership — no manual user
administration in DataHub. The hard dependency is name alignment (`Marketing` etc.) across
the systems, which the seed and the hardcoded mapper jointly guarantee.

---

## Decision 12 — JIT provisioning over SCIM / manual user management

**Status:** Accepted

**Context.** Users authenticated by Keycloak need DataHub identities and group memberships.

**Decision.** Use DataHub OIDC **just-in-time provisioning**
(`AUTH_OIDC_EXTRACT_GROUPS_ENABLED=true`, `AUTH_OIDC_GROUPS_CLAIM=groups`): the user and
their groups are created/synced on each login.

**Alternatives & tradeoffs.**

| Option              | Pros                                                          | Cons                                                                |
| ------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------- |
| **JIT (chosen)**    | Zero pre-provisioning; membership always reflects the latest token; perfect for SSO demos | Users exist only after first login; no deprovisioning on IdP removal |
| SCIM/provisioning   | Lifecycle (create *and* remove); pre-populated directory       | Heavier; not configured here; more infra                            |
| Manual user mgmt    | Full control                                                  | Defeats the point of SSO; doesn't scale                             |

**Consequences.** Frictionless login, but membership is sync-on-login only; offboarding
would need a separate mechanism. Groups are pre-seeded so policies can bind before any user
has logged in.

---

## Decision 13 — Config-driven API seed script over the `acryl-datahub` SDK/CLI

**Status:** Accepted (dev-only)

**Context.** The DataHub-side objects (domains, data products, datasets, groups, policies)
need to be created repeatably, and the *what* (which entities/policies) should be editable
without touching the *how* (the API plumbing).

**Decision.** A single small Python script
([seed_datahub.py](manifests/datahub/seed_datahub.py)) applies declarative config files
([entities.yaml](manifests/datahub/entities.yaml), [policies.yaml](manifests/datahub/policies.yaml))
via the frontend GraphQL API (cookie auth) for metadata/policies and GMS **OpenAPI v3**
(bearer token) for datasets. Its only third-party dependency is **PyYAML**, managed by
`uv` (see [pyproject.toml](pyproject.toml)); the API calls themselves use the standard library.

**Alternatives & tradeoffs.**

| Option                          | Pros                                                                       | Cons                                                              |
| ------------------------------- | -------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| **API script + YAML (chosen)**  | Entities/policies are declarative and editable on their own; shows the exact API contract; idempotent; one tiny, ubiquitous dependency (PyYAML) | We hand-handle auth, idempotency, and the entity-stub existence quirk; needs an env (`uv run`) for PyYAML |
| `acryl-datahub` CLI/SDK         | Higher-level emitters; less boilerplate                                    | Heavy dependency tree; version-coupled to the server; obscures the underlying API |
| Pure-stdlib (inline constants)  | Zero dependencies; runs on any Python 3.x                                  | Config baked into code — editing the catalog means editing the script |
| Manual UI clicks                | No code                                                                    | Not repeatable; error-prone                                       |

**Consequences.** The catalog and policies can be changed by editing YAML alone, and the
script stays small. The cost is one dependency (PyYAML) — so the seed now runs under
`uv run python` / `make seed` rather than a bare `python3` — plus the explicit plumbing to
check `properties`/`exists` rather than trust the non-null entity-by-URN stubs DataHub returns.

---

## Decision 14 — Static dev secrets and HTTP over a secrets manager + TLS

**Status:** Accepted (dev-only)

**Context.** OIDC client secrets, broker secrets, and DB passwords are needed throughout.

**Decision.** For this local environment, use **static secret strings committed in the
manifests** and serve everything over **plain HTTP**, accessed via port-forward.

**Alternatives & tradeoffs.**

| Option                          | Pros                                              | Cons                                                          |
| ------------------------------- | ------------------------------------------------- | ------------------------------------------------------------- |
| **Static secrets + HTTP (chosen)** | Zero external dependencies; fully reproducible from the repo; easy to read/debug | **Not safe for production**: secrets in git, no transport encryption |
| Sealed Secrets / External Secrets / Vault | Real secret hygiene                       | Extra infra/operators; overkill for a laptop demo             |
| TLS everywhere + Ingress        | Encrypted transport; realistic                    | Cert management; ingress/DNS setup; more to maintain locally  |

**Consequences.** Maximally reproducible and transparent for learning, explicitly **not**
production-safe. This is the headline item in the README's "Next steps": swap to a secrets
manager and real TLS/Ingress before any non-local use.

---

## Decision dependency map

```mermaid
flowchart TD
  D1["D1 K8s/Helm"] --> D2["D2 KC Operator"]
  D2 --> D3["D3 External Postgres"]
  D2 --> D8["D8 Manifests + REST script"]
  D4["D4 Separate realms"] --> D5["D5 Identity brokering"]
  D4 --> D6["D6 Front/back hostname split"]
  D5 --> D7["D7 Hardcoded-group mapper"]
  D5 --> D6
  D9["D9 OIDC via extraEnvs"] --> D6
  D12["D12 JIT provisioning"] --> D11["D11 Group+domain policies"]
  D7 --> D11
  D10["D10 Edit-only restriction"] --> D11
  D13["D13 Config-driven seed script"] --> D11
  D14["D14 Dev secrets/HTTP"]
```
