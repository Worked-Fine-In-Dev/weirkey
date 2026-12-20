#!/usr/bin/env bash
# Write the hashed requirements file each release publishes: weirkey-server from the files built
# in DIST, plus every dependency at its uv.lock version, so
# `pip install --require-hashes -r OUTPUT` installs exactly what CI tested and refuses anything else.
# Needs: uv. Usage: scripts/server-requirements.sh DIST OUTPUT
set -euo pipefail
dist=$1
out=$2
root=$(cd "$(dirname "$0")/.." && pwd)
version=$(grep -m1 '^version' "$root/server/pyproject.toml" | cut -d'"' -f2)
shopt -s nullglob
built=("$dist/weirkey_server-$version-"*.whl "$dist/weirkey_server-$version.tar.g"[z])
((${#built[@]})) || { echo "no weirkey-server $version wheel or sdist in $dist" >&2; exit 1; }
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
{
  printf 'weirkey-server==%s' "$version"
  for file in "${built[@]}"; do
    printf ' \\\n    --hash=sha256:%s' "$(sha256sum "$file" | cut -d' ' -f1)"
  done
  printf '\n'
  uv export --directory "$root" --frozen --no-dev --no-emit-workspace --package weirkey-server \
    --format requirements-txt --no-header --quiet
} >"$tmp"
mv "$tmp" "$out"
