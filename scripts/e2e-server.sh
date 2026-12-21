#!/usr/bin/env bash
# Start Weirkey on :8000 for an end-to-end test, as an operator would: with OIDC sign-in from
# scripts/dev-oidc.py, the bootstrap admin creates two admins linked to their sign-ins, then the
# server restarts without WEIRKEY_BOOTSTRAP_ADMIN_TOKEN, which revokes every token it minted, and
# the admins sign in. Writes admin=<ID token> and ops=<ID token>, valid for an hour, to
# $GITHUB_OUTPUT (stdout outside Actions). Leaves both servers running.
set -euo pipefail
: "${WEIRKEY_BOOTSTRAP_ADMIN_TOKEN:?set WEIRKEY_BOOTSTRAP_ADMIN_TOKEN}"
api=http://127.0.0.1:8000
oidc=${RUNNER_TEMP:-$(mktemp -d)}/dev-oidc
dev_oidc() { uv run --no-sync python "$(dirname "$0")/dev-oidc.py" "$@"; }

dev_oidc serve "$oidc" --port 8443 >&2 &
for _ in $(seq 30); do [[ -s $oidc/issuer ]] && break; sleep 1; done
export WEIRKEY_OIDC_ISSUER=$(<"$oidc/issuer") WEIRKEY_OIDC_CLIENT_ID=weirkey-dev
export SSL_CERT_FILE=$oidc/ca-bundle.pem

up() { curl -sf "$api/healthz" >/dev/null; }
serve() {
  uv run --no-sync uvicorn weirkey_server.main:app --port 8000 >&2 &
  pid=$!
  for _ in $(seq 30); do up && return; sleep 1; done
  echo "Weirkey didn't start" >&2
  exit 1
}
add_admin() {
  curl -sf -H "Authorization: Bearer $WEIRKEY_BOOTSTRAP_ADMIN_TOKEN" -H "Content-Type: application/json" \
    -X POST "$api/v1/actors" \
    -d "{\"kind\":\"human\",\"name\":\"$1\",\"is_admin\":true,\"external_id\":\"oidc:$1\"}" >/dev/null
}
sign_in() {
  local token
  token=$(dev_oidc token "$oidc" "$1")
  for _ in $(seq 30); do
    curl -sf -H "Authorization: Bearer $token" "$api/v1/actors/me" >/dev/null && echo "$token" && return
    sleep 1
  done
  echo "$1 couldn't sign in" >&2
  exit 1
}

serve
add_admin e2e-admin
add_admin e2e-ops
kill "$pid"
for _ in $(seq 30); do up || break; sleep 1; done
if up; then echo "Weirkey didn't stop" >&2; exit 1; fi
unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
serve
admin=$(sign_in e2e-admin)
ops=$(sign_in e2e-ops)

if [[ -n ${GITHUB_ACTIONS:-} ]]; then echo "::add-mask::$admin" && echo "::add-mask::$ops"; fi
printf 'admin=%s\nops=%s\n' "$admin" "$ops" >>"${GITHUB_OUTPUT:-/dev/stdout}"
