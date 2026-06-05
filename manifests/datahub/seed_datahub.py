#!/usr/bin/env python3
"""Seed this DataHub instance with the Marketing/Analytics domains, their data
products, sample datasets, and the edit-only domain access policies.

The catalog entities and access policies are defined in sibling config files
(`entities.yaml`, `policies.yaml`); this script just applies them. It avoids the
heavy `acryl-datahub` SDK/CLI and talks to the APIs directly:
  * the frontend GraphQL API (cookie auth) for domains/data products/policies, and
  * GMS OpenAPI v3 (bearer-token auth) for emitting datasets.

Requires PyYAML (managed by uv — see pyproject.toml). The script is idempotent:
re-running skips objects that already exist.

Usage:
    uv run python seed_datahub.py        # or: make seed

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

import yaml

FRONTEND = os.environ.get("DATAHUB_FRONTEND", "http://localhost:9002").rstrip("/")
GMS = os.environ.get("DATAHUB_GMS", "http://localhost:8090").rstrip("/")
USER = os.environ.get("DATAHUB_USER", "datahub")
PASS = os.environ.get("DATAHUB_PASS", "datahub")

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_yaml(name):
    path = os.path.join(HERE, name)
    try:
        with open(path) as fh:
            return yaml.safe_load(fh) or {}
    except FileNotFoundError:
        raise SystemExit(f"config file not found: {path}")
    except yaml.YAMLError as exc:
        raise SystemExit(f"invalid YAML in {path}: {exc}")


# Catalog entities and access policies live in sibling YAML config files.
_entities = _load_yaml("entities.yaml")
_policies_cfg = _load_yaml("policies.yaml")

DOMAINS = _entities.get("domains", [])
GROUPS = _entities.get("groups", [])
DATA_PRODUCTS = _entities.get("data_products", [])
DATASETS = _entities.get("datasets", [])

# Privileges that together amount to "can edit this entity" (no view privileges:
# viewing all entities stays globally allowed, per the edit-only access model).
EDIT_PRIVILEGES = _policies_cfg.get("edit_privileges", [])
POLICIES = _policies_cfg.get("policies", [])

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


def ds_urn(ds):
    return dataset_urn(ds["table"], ds.get("platform", "snowflake"), ds.get("env", "PROD"))


def emit_datasets(token):
    payload = []
    for ds in DATASETS:
        payload.append({
            "urn": ds_urn(ds),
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
        if ds.get("product"):
            by_product.setdefault(ds["product"], []).append(ds_urn(ds))
    for product_id, urns in by_product.items():
        gql("mutation($i:BatchSetDataProductInput!){ batchSetDataProduct(input:$i) }",
            {"i": {"dataProductUrn": f"urn:li:dataProduct:{product_id}", "resourceUrns": urns}})
        print(f"[ok]   linked {len(urns)} dataset(s) to data product {product_id}")


def existing_policy_names():
    data = gql("query{ listPolicies(input:{start:0,count:1000}){ policies{ name } } }")
    return {p["name"] for p in data["listPolicies"]["policies"]}


def create_policies():
    existing = existing_policy_names()
    for p in POLICIES:
        name = p["name"]
        if name in existing:
            print(f"[skip] policy '{name}' already exists")
            continue
        # METADATA policies carry a `resources` filter; PLATFORM policies have none.
        gql("mutation($i:PolicyUpdateInput!){ createPolicy(input:$i) }",
            {"i": {"type": p.get("type", "METADATA"), "name": name,
                   "state": p.get("state", "ACTIVE"), "description": p.get("description", ""),
                   "resources": p.get("resources"), "privileges": p.get("privileges", EDIT_PRIVILEGES),
                   "actors": {"groups": p.get("groups", []), "users": p.get("users", []),
                              "resourceOwners": False, "allUsers": False, "allGroups": False}}})
        print(f"[ok]   policy '{name}'")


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
