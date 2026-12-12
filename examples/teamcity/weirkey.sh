#!/bin/sh
# .teamcity/weirkey.sh: the step of the build Weirkey queues for an approved Terraform request.
# A script file, not inline script content, so TeamCity never substitutes build parameters into it.
set -eu
if ! printf '%s' "${WEIRKEY_RUN_ID:-}" | grep -Eqx '[0-9a-f-]{36}' ||
   ! printf '%s' "${WEIRKEY_WORKSPACE:-}" | grep -Eqx '\.|[A-Za-z0-9_][A-Za-z0-9_./-]{0,89}' ||
   printf '%s' "$WEIRKEY_WORKSPACE" | grep -q '\.\.'; then
  echo "invalid WEIRKEY_RUN_ID or WEIRKEY_WORKSPACE"; exit 1
fi
# This step gets WEIRKEY_RUNNER_TOKEN: pin an exact release, which PyPI never changes.
# Replace RELEASE_VERSION with a release that has `weirkey terraform run` before use.
# Agents keep their files between builds; the saved plan can hold secret values.
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
export PLANFILE="$tmp/weirkey.tfplan"
python3 -m venv "$tmp/venv" && "$tmp/venv/bin/pip" install -q "weirkey==RELEASE_VERSION"
cd "$WEIRKEY_WORKSPACE"
terraform init -input=false
# Set on the command, not as a parameter: a custom build can't send the token elsewhere.
WEIRKEY_API_URL=https://weirkey.example.com "$tmp/venv/bin/weirkey" terraform run
