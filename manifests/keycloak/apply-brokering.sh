#!/usr/bin/env bash
# Apply Keycloak identity brokering to the ALREADY-RUNNING realms.
#
# The brokering config also lives declaratively in the realm-*.yaml manifests, but
# the Keycloak Operator's KeycloakRealmImport only imports a realm ONCE and does not
# update an existing realm on re-apply. So on a cluster where the realms already
# exist, this script wires brokering via the Admin REST API instead. It is
# idempotent: objects that already exist are left alone.
#
# It configures, in the `datahub` realm, two OIDC identity providers pointing at the
# datahub-marketing / datahub-analytics realms, hard-assigns each brokered user to the
# matching group, and registers the broker client in each source realm.
#
# Requires: kubectl (to read the bootstrap admin secret), curl, jq, and a port-forward
# to Keycloak on localhost:8085.
set -euo pipefail

KC="${KC:-http://localhost:8085}"
NS="${KC_NAMESPACE:-keycloak}"

# domain | idp-alias | broker-client-secret  (must match the realm-*.yaml manifests)
DOMAINS=(
  "Marketing|datahub-marketing|mkt-broker-secret-7Hd2Kp9Lq"
  "Analytics|datahub-analytics|ana-broker-secret-3Fg8Rt5Yw"
)

admin_user=$(kubectl get secret keycloak-initial-admin -n "$NS" -o jsonpath='{.data.username}' | base64 -d)
admin_pass=$(kubectl get secret keycloak-initial-admin -n "$NS" -o jsonpath='{.data.password}' | base64 -d)
TOK=$(curl -s -X POST "$KC/realms/master/protocol/openid-connect/token" \
  -d client_id=admin-cli -d grant_type=password \
  -d "username=$admin_user" -d "password=$admin_pass" | jq -r .access_token)
[ -n "$TOK" ] && [ "$TOK" != "null" ] || { echo "ERROR: could not get admin token"; exit 1; }
echo "[auth] obtained admin token"

api() { # METHOD PATH [BODY]
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    curl -s -o /dev/null -w "%{http_code}" -X "$method" "$KC/admin$path" \
      -H "Authorization: Bearer $TOK" -H "Content-Type: application/json" -d "$body"
  else
    curl -s -X "$method" "$KC/admin$path" -H "Authorization: Bearer $TOK"
  fi
}

for entry in "${DOMAINS[@]}"; do
  IFS='|' read -r group alias secret <<<"$entry"
  src="$alias"   # source realm name equals the IdP alias here

  # 1. broker client in the source realm
  count=$(api GET "/realms/$src/clients?clientId=broker-datahub" | jq 'length')
  if [ "$count" = "0" ]; then
    code=$(api POST "/realms/$src/clients" "$(jq -nc --arg s "$secret" --arg a "$alias" '{
      clientId:"broker-datahub", name:"DataHub Broker", enabled:true, protocol:"openid-connect",
      publicClient:false, secret:$s, standardFlowEnabled:true, directAccessGrantsEnabled:false,
      redirectUris:["http://localhost:8085/realms/datahub/broker/\($a)/endpoint"],
      webOrigins:["http://localhost:8085"] }')")
    echo "[ok]   $src: created broker-datahub client (HTTP $code)"
  else
    echo "[skip] $src: broker-datahub client already exists"
  fi

  # 2. group in the datahub realm
  gcount=$(api GET "/realms/datahub/groups?search=$group" | jq --arg g "$group" '[.[]|select(.name==$g)]|length')
  if [ "$gcount" = "0" ]; then
    code=$(api POST "/realms/datahub/groups" "$(jq -nc --arg g "$group" '{name:$g}')")
    echo "[ok]   datahub: created group $group (HTTP $code)"
  else
    echo "[skip] datahub: group $group already exists"
  fi

  # 3. identity provider in the datahub realm
  if [ "$(api GET "/realms/datahub/identity-provider/instances/$alias" | jq -r '.alias // "none"')" = "none" ]; then
    code=$(api POST "/realms/datahub/identity-provider/instances" "$(jq -nc --arg a "$alias" --arg s "$secret" '{
      alias:$a, displayName:($a|sub("datahub-";"")|ascii_upcase[0:1]+.[1:]+" Domain"),
      providerId:"oidc", enabled:true, trustEmail:true, storeToken:false,
      firstBrokerLoginFlowAlias:"first broker login",
      config:{
        clientId:"broker-datahub", clientSecret:$s, clientAuthMethod:"client_secret_post",
        authorizationUrl:"http://localhost:8085/realms/\($a)/protocol/openid-connect/auth",
        tokenUrl:"http://keycloak-service.keycloak:8080/realms/\($a)/protocol/openid-connect/token",
        jwksUrl:"http://keycloak-service.keycloak:8080/realms/\($a)/protocol/openid-connect/certs",
        userInfoUrl:"http://keycloak-service.keycloak:8080/realms/\($a)/protocol/openid-connect/userinfo",
        logoutUrl:"http://localhost:8085/realms/\($a)/protocol/openid-connect/logout",
        issuer:"http://localhost:8085/realms/\($a)",
        useJwksUrl:"true", validateSignature:"true", syncMode:"FORCE", defaultScope:"openid profile email"
      } }')")
    echo "[ok]   datahub: created identity provider $alias (HTTP $code)"
  else
    echo "[skip] datahub: identity provider $alias already exists"
  fi

  # 4. hardcoded-group mapper on the IdP -> assign brokered users to the group
  mcount=$(api GET "/realms/datahub/identity-provider/instances/$alias/mappers" | jq 'length')
  if [ "$mcount" = "0" ]; then
    code=$(api POST "/realms/datahub/identity-provider/instances/$alias/mappers" "$(jq -nc --arg a "$alias" --arg g "/$group" '{
      name:"\($a)-group", identityProviderAlias:$a, identityProviderMapper:"oidc-hardcoded-group-idp-mapper",
      config:{syncMode:"INHERIT", group:$g} }')")
    echo "[ok]   datahub: created hardcoded-group mapper for $alias -> /$group (HTTP $code)"
  else
    echo "[skip] datahub: mapper for $alias already exists"
  fi
done

echo "Brokering applied."
