#!/usr/bin/env bash
# Installs uv and uvx into DIR from the digest-pinned uv stage of server/Dockerfile, which
# Dependabot keeps current, so release builds run the same verified uv as the image build.
set -euo pipefail

dest=${1:?usage: scripts/install-uv.sh DIR}
image=$(awk '$1 == "FROM" && $NF == "uv" {print $2}' "$(dirname "$0")/../server/Dockerfile")
[[ $image == *@sha256:* ]] || { echo "::error::the uv stage in server/Dockerfile needs an @sha256: digest" >&2; exit 1; }

mkdir -p "$dest"
container=$(docker create "$image" /uv)
trap 'docker rm "$container" >/dev/null' EXIT
docker cp "$container:/uv" "$dest/uv"
docker cp "$container:/uvx" "$dest/uvx"
"$dest/uv" --version
