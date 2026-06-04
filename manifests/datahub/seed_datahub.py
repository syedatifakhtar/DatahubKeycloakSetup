#!/usr/bin/env python3
"""Seed this DataHub instance with the Marketing/Analytics domains, their data
products, sample datasets, and the edit-only domain access policies.

Pure standard library (no `acryl-datahub` needed) so it runs on any Python 3.x
without installing wheels. It talks to:
  * the frontend GraphQL API (cookie auth) for domains/data products/policies, and
  * GMS OpenAPI v3 (bearer-token auth) for emitting datasets.

The script is idempotent: re-running skips objects that already exist.

Usage:
    python3 seed_datahub.py

Environment overrides (defaults target the local port-forwards):
    DATAHUB_FRONTEND   default http://localhost:9002
    DATAHUB_GMS        default http://localhost:8090
    DATAHUB_USER       default datahub
    DATAHUB_PASS       default datahub
"""
import http.cookiejar
import json
import os
import urllib.error
import urllib.request

FRONTEND = os.environ.get("DATAHUB_FRONTEND", "http://localhost:9002").rstrip("/")
GMS = os.environ.get("DATAHUB_GMS", "http://localhost:8090").rstrip("/")
USER = os.environ.get("DATAHUB_USER", "datahub")
PASS = os.environ.get("DATAHUB_PASS", "datahub")

# Privileges that together amount to "can edit this entity" (no view privileges:
# viewing all entities stays globally allowed, per the edit-only access model).
EDIT_PRIVILEGES = [
    "EDIT_ENTITY",
    "EDIT_ENTITY_TAGS",
    "EDIT_ENTITY_GLOSSARY_TERMS",
    "EDIT_ENTITY_OWNERS",
    "EDIT_ENTITY_DOCS",
    "EDIT_ENTITY_DOC_LINKS",
    "EDIT_ENTITY_STATUS",
    "EDIT_ENTITY_PROPERTIES",
    "EDIT_DEPRECATION_PRIVILEGE",
    "EDIT_DATASET_COL_DESCRIPTION",
    "EDIT_DATASET_COL_TAGS",
    "EDIT_DATASET_COL_GLOSSARY_TERMS",
    "EDIT_LINEAGE",
]

DOMAINS = [
    {"id": "marketing", "name": "Marketing",
     "description": "Marketing domain - campaigns, ad spend, and lead generation data."},
    {"id": "analytics", "name": "Analytics",
     "description": "Analytics domain - product, behavioral, and engagement data."},
]

# Groups are pre-created so the policies below bind to a real group URN. OIDC login
# (JIT provisioning) later populates their membership from the Keycloak groups claim.
GROUPS = [
    {"id": "Marketing", "name": "Marketing", "description": "Marketing domain users."},
    {"id": "Analytics", "name": "Analytics", "description": "Analytics domain users."},
    {"id": "platform-admins", "name": "platform-admins",
     "description": "Platform administrators - edit access across all domains."},
]

DATA_PRODUCTS = [
    {"id": "campaign-performance", "domain": "marketing", "name": "Campaign Performance",
     "description": "Cross-channel campaign metrics and ROI."},
    {"id": "lead-funnel", "domain": "marketing", "name": "Lead Funnel",
     "description": "Lead capture and conversion funnel."},
    {"id": "product-analytics", "domain": "analytics", "name": "Product Analytics",
     "description": "Product usage and feature adoption."},
    {"id": "user-engagement", "domain": "analytics", "name": "User Engagement",
     "description": "Sessions, retention, and engagement metrics."},
]

# name -> snowflake table; assigned to a domain and (optionally) a data product.
DATASETS = [
    {"table": "marketing_db.campaigns", "domain": "marketing", "product": "campaign-performance",
     "description": "Per-campaign delivery and spend facts."},
    {"table": "marketing_db.ad_spend", "domain": "marketing", "product": "campaign-performance",
     "description": "Daily ad spend by channel."},
    {"table": "marketing_db.leads", "domain": "marketing", "product": "lead-funnel",
     "description": "Inbound leads and their source attribution."},
    {"table": "analytics_db.events", "domain": "analytics", "product": "product-analytics",
     "description": "Raw product clickstream events."},
    {"table": "analytics_db.sessions", "domain": "analytics", "product": "user-engagement",
     "description": "Sessionized user activity."},
    {"table": "analytics_db.funnel", "domain": "analytics", "product": "user-engagement",
     "description": "Step-by-step conversion funnel."},
]

_cookies = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_cookies))


def _http(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        resp = _opener.open(req, timeout=30)
        raw = resp.read().decode()
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"HTTP {exc.code} on {method} {url}: {exc.read().decode()[:500]}")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def gql(query, variables=None):
    out = _http("POST", f"{FRONTEND}/api/graphql", {"query": query, "variables": variables or {}})
    if out.get("errors"):
        raise SystemExit("GraphQL error: " + json.dumps(out["errors"])[:600])
    return out["data"]


def gql_try(query, variables=None):
    """Like gql() but returns (data, errors) instead of aborting on errors."""
    out = _http("POST", f"{FRONTEND}/api/graphql", {"query": query, "variables": variables or {}})
    return out.get("data"), out.get("errors")


def _already_exists(errors):
    return bool(errors) and any("already exists" in (e.get("message", "").lower()) for e in errors)


def login():
    _http("POST", f"{FRONTEND}/logIn", {"username": USER, "password": PASS})
    print(f"[auth] logged in as {USER}")


def mint_token():
    data = gql(
        "mutation($i: CreateAccessTokenInput!){ createAccessToken(input:$i){ accessToken } }",
        {"i": {"type": "PERSONAL", "actorUrn": f"urn:li:corpuser:{USER}",
               "duration": "ONE_HOUR", "name": "seed-script"}},
    )
    print("[auth] minted personal access token")
    return data["createAccessToken"]["accessToken"]


# Entity-by-urn resolvers return a non-null stub even when nothing was ingested,
# so existence is judged by whether the entity has the `properties` we would set
# (CorpGroup exposes a dedicated `exists` field, so use that).
def _has_properties(field, urn):
    data = gql(f"query($u:String!){{ {field}(urn:$u){{ properties {{ name }} }} }}", {"u": urn})
    return bool((data.get(field) or {}).get("properties"))


def _create(label, exists_fn, urn, mutation, variables):
    if exists_fn(urn):
        print(f"[skip] {label} already exists")
        return
    _, errs = gql_try(mutation, variables)
    if errs and not _already_exists(errs):
        raise SystemExit(f"{label}: " + json.dumps(errs)[:500])
    print(f"[ok]   {label} -> {urn}")


def create_domains():
    for d in DOMAINS:
        _create(f"domain {d['name']}", lambda u: _has_properties("domain", u),
                f"urn:li:domain:{d['id']}",
                "mutation($i:CreateDomainInput!){ createDomain(input:$i) }",
                {"i": {"id": d["id"], "name": d["name"], "description": d["description"]}})


def create_groups():
    for g in GROUPS:
        _create(f"group {g['name']}",
                lambda u: bool((gql("query($u:String!){ corpGroup(urn:$u){ exists } }",
                                    {"u": u}).get("corpGroup") or {}).get("exists")),
                f"urn:li:corpGroup:{g['id']}",
                "mutation($i:CreateGroupInput!){ createGroup(input:$i) }",
                {"i": {"id": g["id"], "name": g["name"], "description": g["description"]}})


def create_data_products():
    for p in DATA_PRODUCTS:
        _create(f"data product {p['name']} (domain: {p['domain']})",
                lambda u: _has_properties("dataProduct", u),
                f"urn:li:dataProduct:{p['id']}",
                "mutation($i:CreateDataProductInput!){ createDataProduct(input:$i){ urn } }",
                {"i": {"id": p["id"], "domainUrn": f"urn:li:domain:{p['domain']}",
                       "properties": {"name": p["name"], "description": p["description"]}}})


def dataset_urn(table, platform="snowflake", env="PROD"):
    return f"urn:li:dataset:(urn:li:dataPlatform:{platform},{table},{env})"


def emit_datasets(token):
    payload = []
    for ds in DATASETS:
        payload.append({
            "urn": dataset_urn(ds["table"]),
            "datasetProperties": {"value": {"name": ds["table"], "description": ds["description"]}},
            "domains": {"value": {"domains": [f"urn:li:domain:{ds['domain']}"]}},
            "subTypes": {"value": {"typeNames": ["Table"]}},
        })
    _http("POST", f"{GMS}/openapi/v3/entity/dataset", payload,
          {"Authorization": f"Bearer {token}"})
    for ds in DATASETS:
        print(f"[ok]   dataset {ds['table']} (domain: {ds['domain']})")


def link_assets():
    # Group datasets under their data product.
    by_product = {}
    for ds in DATASETS:
        by_product.setdefault(ds["product"], []).append(dataset_urn(ds["table"]))
    for product_id, urns in by_product.items():
        gql("mutation($i:BatchSetDataProductInput!){ batchSetDataProduct(input:$i) }",
            {"i": {"dataProductUrn": f"urn:li:dataProduct:{product_id}", "resourceUrns": urns}})
        print(f"[ok]   linked {len(urns)} dataset(s) to data product {product_id}")


def existing_policy_names():
    data = gql("query{ listPolicies(input:{start:0,count:1000}){ policies{ name } } }")
    return {p["name"] for p in data["listPolicies"]["policies"]}


def create_policy(name, description, resources, group_urns, existing):
    if name in existing:
        print(f"[skip] policy '{name}' already exists")
        return
    gql("mutation($i:PolicyUpdateInput!){ createPolicy(input:$i) }",
        {"i": {"type": "METADATA", "name": name, "state": "ACTIVE", "description": description,
               "resources": resources, "privileges": EDIT_PRIVILEGES,
               "actors": {"groups": group_urns, "users": [], "resourceOwners": False,
                          "allUsers": False, "allGroups": False}}})
    print(f"[ok]   policy '{name}'")


def create_policies():
    existing = existing_policy_names()
    for d in DOMAINS:
        create_policy(
            name=f"{d['name']} - edit own domain",
            description=f"{d['name']} group may edit only entities in the {d['name']} domain.",
            resources={"filter": {"criteria": [
                {"field": "DOMAIN", "values": [f"urn:li:domain:{d['id']}"], "condition": "EQUALS"}]}},
            group_urns=[f"urn:li:corpGroup:{d['name']}"],
            existing=existing,
        )
    create_policy(
        name="Platform Admins - edit all domains",
        description="platform-admins group may edit entities across every domain.",
        resources={"allResources": True},
        group_urns=["urn:li:corpGroup:platform-admins"],
        existing=existing,
    )


def main():
    login()
    token = mint_token()
    print("\n== domains ==")
    create_domains()
    print("\n== groups ==")
    create_groups()
    print("\n== data products ==")
    create_data_products()
    print("\n== sample datasets ==")
    emit_datasets(token)
    print("\n== link datasets to data products ==")
    link_assets()
    print("\n== access policies (edit-only) ==")
    create_policies()
    print("\nSeed complete.")


if __name__ == "__main__":
    main()
