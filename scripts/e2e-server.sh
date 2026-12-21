#!/usr/bin/env bash
# Start Weirkey on :8000 for an end-to-end test, as an operator would: the bootstrap admin creates
# two admins, then the server restarts without WEIRKEY_BOOTSTRAP_ADMIN_TOKEN, since nothing it set
# up on both sides can be approved while it is set. Writes admin=<token> and ops=<token> to
# $GITHUB_OUTPUT (stdout outside Actions). Leaves the server running.
set -euo pipefail
: "${WEIRKEY_BOOTSTRAP_ADMIN_TOKEN:?set WEIRKEY_BOOTSTRAP_ADMIN_TOKEN}"
api=http://127.0.0.1:8000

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
    -X POST "$api/v1/actors" -d "{\"kind\":\"human\",\"name\":\"$1\",\"is_admin\":true}" | jq -er .token
}

serve
admin=$(add_admin e2e-admin)
ops=$(add_admin e2e-ops)
kill "$pid"
for _ in $(seq 30); do up || break; sleep 1; done
if up; then echo "Weirkey didn't stop" >&2; exit 1; fi
unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN
serve

if [[ -n ${GITHUB_ACTIONS:-} ]]; then echo "::add-mask::$admin" && echo "::add-mask::$ops"; fi
printf 'admin=%s\nops=%s\n' "$admin" "$ops" >>"${GITHUB_OUTPUT:-/dev/stdout}"
