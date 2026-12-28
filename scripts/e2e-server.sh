#!/usr/bin/env bash
# Start Weirkey on :8000 for an end-to-end test, as an operator would: with OIDC sign-in from the
# trial Keycloak realm (deploy/keycloak), the bootstrap admin creates two admins linked to its
# users ops and sec, then the server restarts without WEIRKEY_BOOTSTRAP_ADMIN_TOKEN, which
# revokes every token it minted, and the admins sign in. Writes admin=<ID token> and
# ops=<ID token>, valid for an hour, to $GITHUB_OUTPUT (stdout outside Actions). Leaves Weirkey
# and the weirkey-e2e-keycloak container running.
set -euo pipefail
: "${WEIRKEY_BOOTSTRAP_ADMIN_TOKEN:?set WEIRKEY_BOOTSTRAP_ADMIN_TOKEN}"
api=http://127.0.0.1:8000
keycloak=quay.io/keycloak/keycloak:26.8.4-2@sha256:d6fa62cdbf02f731d58ecc23d26dc90d3696a7bd839d6452189ad19b454bb165
realm=$(cd "$(dirname "$0")/../deploy/keycloak" && pwd)
tls=${RUNNER_TEMP:-$(mktemp -d)}/keycloak
issuer=https://localhost:8443/realms/weirkey

"$realm/trial-certs.sh" "$tls"
docker run -d --rm --name weirkey-e2e-keycloak -p 127.0.0.1:8443:8443 \
  -e KC_HOSTNAME=https://localhost:8443 -e KC_HTTP_ENABLED=false \
  -e KC_HTTPS_CERTIFICATE_FILE=/opt/keycloak/conf/trial/tls.pem \
  -e KC_HTTPS_CERTIFICATE_KEY_FILE=/opt/keycloak/conf/trial/tls.key \
  -v "$tls/tls.pem:/opt/keycloak/conf/trial/tls.pem:ro" \
  -v "$tls/tls.key:/opt/keycloak/conf/trial/tls.key:ro" \
  -v "$realm/weirkey-realm.json:/opt/keycloak/data/import/weirkey-realm.json:ro" \
  "$keycloak" start-dev --import-realm >&2
curl -sSf --cacert "$tls/ca.pem" --retry 120 --retry-delay 1 --retry-all-errors -o /dev/null \
  "$issuer/.well-known/openid-configuration"
export WEIRKEY_OIDC_ISSUER=$issuer WEIRKEY_OIDC_CLIENT_ID=weirkey SSL_CERT_FILE=$tls/ca-bundle.pem

up() { curl -sf "$api/healthz" >/dev/null; }
serve() {
  uv run --no-sync uvicorn weirkey_server.main:app --port 8000 >&2 &
  pid=$!
  for _ in $(seq 30); do up && return; sleep 1; done
  echo "Weirkey didn't start" >&2
  exit 1
}
# The ID of each user in the trial realm, which is their sub claim.
sub() { jq -r --arg u "$1" '.users[] | select(.username == $u) | .id' "$realm/weirkey-realm.json"; }
add_admin() {
  curl -sf -H "Authorization: Bearer $WEIRKEY_BOOTSTRAP_ADMIN_TOKEN" -H "Content-Type: application/json" \
    -X POST "$api/v1/actors" \
    -d "{\"kind\":\"human\",\"name\":\"$1\",\"is_admin\":true,\"external_id\":\"oidc:$(sub "$2")\"}" >/dev/null
}
sign_in() {
  local token
  token=$(curl -sSf --cacert "$tls/ca.pem" -d grant_type=password -d client_id=weirkey -d scope=openid \
    -d username="$1" -d password="$1-trial-password" "$issuer/protocol/openid-connect/token" | jq -r .id_token)
  for _ in $(seq 30); do
    curl -sf -H "Authorization: Bearer $token" "$api/v1/actors/me" >/dev/null && echo "$token" && return
    sleep 1
  done
  echo "$1 couldn't sign in" >&2
  exit 1
}

serve
add_admin e2e-admin ops
add_admin e2e-ops sec
kill "$pid"
for _ in $(seq 30); do up || break; sleep 1; done
if up; then echo "Weirkey didn't stop" >&2; exit 1; fi
unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
serve
admin=$(sign_in ops)
ops=$(sign_in sec)

if [[ -n ${GITHUB_ACTIONS:-} ]]; then echo "::add-mask::$admin" && echo "::add-mask::$ops"; fi
printf 'admin=%s\nops=%s\n' "$admin" "$ops" >>"${GITHUB_OUTPUT:-/dev/stdout}"
