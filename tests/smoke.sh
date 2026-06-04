#!/usr/bin/env bash
# Fast smoke tests: namespaces exist, key workloads are ready, and the HTTP endpoints
# answer through the port-forwards. No auth, no writes — safe to run anytime.
#
# Assumes `make forward` has been run. Override endpoints with KC / FE / GMS env vars.
set -uo pipefail

KC="${KC:-http://localhost:8085}"
FE="${FE:-http://localhost:9002}"
GMS="${GMS:-http://localhost:8090}"

pass=0; fail=0
ok()  { echo "  PASS  $1"; pass=$((pass+1)); }
ko()  { echo "  FAIL  $1"; fail=$((fail+1)); }

ready() { # desc  kind/name  namespace
  if kubectl wait --for=condition=Available "$2" -n "$3" --timeout=10s >/dev/null 2>&1; then
    ok "$1"
  elif kubectl rollout status "$2" -n "$3" --timeout=10s >/dev/null 2>&1; then
    ok "$1"
  else
    ko "$1 ($2 in $3 not ready)"
  fi
}

http() { # desc  url  want-code
  local code; code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$2" 2>/dev/null)
  [ "$code" = "$3" ] && ok "$1 ($code)" || ko "$1 (got '$code', want $3)"
}

echo "== namespaces =="
for n in argocd keycloak datahub; do
  kubectl get namespace "$n" >/dev/null 2>&1 && ok "namespace $n exists" || ko "namespace $n missing"
done

echo "== workloads ready =="
ready "argocd-server"            deployment/argocd-server            argocd
ready "keycloak statefulset"     statefulset/keycloak                keycloak
ready "keycloak-operator"        deployment/keycloak-operator        keycloak
ready "postgres-db"              deployment/postgres-db              keycloak
ready "datahub-gms"              deployment/datahub-datahub-gms      datahub
ready "datahub-frontend"         deployment/datahub-datahub-frontend datahub

echo "== keycloak realm discovery =="
for r in datahub datahub-marketing datahub-analytics; do
  http "realm $r discovery" "$KC/realms/$r/.well-known/openid-configuration" 200
done

echo "== datahub endpoints =="
http "frontend root"  "$FE/"        200
http "GMS /config"    "$GMS/config" 200

echo "== /sso redirects to keycloak =="
loc=$(curl -s -o /dev/null -D - --max-time 10 "$FE/sso" 2>/dev/null | tr -d '\r' | awk 'tolower($1)=="location:"{print $2}')
if echo "$loc" | grep -q 'localhost:8085' && echo "$loc" | grep -q 'client_id=datahub'; then
  ok "/sso -> keycloak authorize (client_id=datahub)"
else
  ko "/sso redirect unexpected: ${loc:-<none>}"
fi

echo
echo "smoke: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
