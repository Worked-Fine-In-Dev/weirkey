#!/usr/bin/env bash
# Runs `weirkey gate` from the SDK in this checkout of the action, so the action and the CLI
# always match. Inputs arrive as environment variables, never interpolated into the script.
set -euo pipefail

echo "::add-mask::$WEIRKEY_TOKEN"

trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  printf '%s' "${s%"${s##*[![:space:]]}"}"
}

args=(gate --timeout "$INPUT_TIMEOUT" --json)
if [[ -n "$INPUT_JUSTIFICATION" ]]; then args+=(--justification "$INPUT_JUSTIFICATION"); fi
if [[ -n "$INPUT_SYSTEM" ]]; then args+=(--system "$INPUT_SYSTEM"); fi
if [[ -n "$INPUT_ACTION" ]]; then args+=(--action "$INPUT_ACTION" --duration "$INPUT_DURATION"); fi
# Passed even without `action`, so the CLI rejects them instead of the gate silently dropping them.
while IFS= read -r line; do
  line=$(trim "$line")
  if [[ -n "$line" ]]; then args+=(--resource "$line"); fi
done <<<"$INPUT_RESOURCES"
while IFS= read -r line; do
  line=$(trim "$line")
  if [[ -n "$line" ]]; then args+=(--param "$line"); fi
done <<<"$INPUT_PARAMS"
if [[ "$INPUT_EXECUTE" == "true" ]]; then args+=(--execute); fi
# `--` so request text starting with a dash (e.g. "--help") is never read as an option.
args+=(-- "$INPUT_REQUEST")

# This script holds the Weirkey token, so nothing is resolved or built here: the SDK's
# dependencies come from the repository's uv.lock (exact versions and hashes, wheels only) and
# the SDK itself runs from this checkout of the action.
root="$GITHUB_ACTION_PATH/../.."
export UV_PROJECT_ENVIRONMENT="$RUNNER_TEMP/weirkey-gate-venv"
uv sync --quiet --frozen --no-dev --no-build --reinstall --package weirkey \
  --no-install-project --python '>=3.12' --project "$root"

out="$RUNNER_TEMP/weirkey-gate-$$.json"
# Cancelling a job signals this script, not its children, so pass the signal on: `weirkey gate`
# then cancels the request. Keep waiting until it has exited.
PYTHONPATH="$root/sdk-python/src" uv run --no-sync --frozen --package weirkey --project "$root" \
  python -P -m weirkey "${args[@]}" >"$out" &
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null || true' INT TERM
code=0
while true; do
  wait "$pid" && code=0 || code=$?
  kill -0 "$pid" 2>/dev/null || break
done
trap - INT TERM

if id=$(jq -r '.id // empty' "$out" 2>/dev/null) && [[ -n "$id" ]]; then
  status=$(jq -r '.status' "$out")
  # The full request is visible to anyone who can read the logs; print only what the run needs.
  jq '{id, status, system_id, scope, policy: (.decisions[-1] // null | if . then {outcome, reasons} else null end)}' "$out"
  {
    echo "request-id=$id"
    echo "status=$status"
  } >>"$GITHUB_OUTPUT"
  jq -r '"Weirkey request `\(.id)`: **\(.status)**"
    + (if (.decisions | length) > 0 then " (policy: \(.decisions[-1].reasons | join("; ")))" else "" end)' \
    "$out" >>"$GITHUB_STEP_SUMMARY"
fi
rm -f "$out"
exit "$code"
