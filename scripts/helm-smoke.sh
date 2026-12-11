#!/usr/bin/env bash
# Install the chart into a kind cluster and walk one request end to end:
# ask -> auto-approved by the starter policy -> collect a kubeconfig -> it can restart only
# the named deployment -> cancel -> access is gone.
# Needs: kind, kubectl, helm, docker, uv. Usage: scripts/helm-smoke.sh [kind cluster name]
set -euo pipefail
cluster=${1:-weirkey}
ns=weirkey-smoke
apps=weirkey-smoke-apps
token=wk_smoke_$(openssl rand -hex 16)
work=$(mktemp -d)
# Act on the named kind cluster, whatever the current kubectl context is.
kind get kubeconfig --name "$cluster" >"$work/admin.kubeconfig"
export KUBECONFIG=$work/admin.kubeconfig
created=()
cleanup() {
  [[ -n ${pf:-} ]] && kill "$pf" 2>/dev/null || true
  if ((${#created[@]})); then
    helm uninstall weirkey -n "$ns" --wait >/dev/null 2>&1 || true
    kubectl delete ns "${created[@]}" --ignore-not-found --wait=false >/dev/null
  fi
  rm -rf "$work"
}
trap cleanup EXIT

# Only ever delete namespaces this run created.
for n in "$ns" "$apps"; do
  if kubectl get ns "$n" >/dev/null 2>&1; then
    echo "namespace $n already exists; delete it or use another cluster"; exit 1
  fi
done

docker build -q -t weirkey-server:smoke -f server/Dockerfile .
kind load docker-image weirkey-server:smoke --name "$cluster"

kubectl create ns "$apps"
created+=("$apps")
kubectl create ns "$ns"
created+=("$ns")
kubectl -n "$apps" create deployment payments --image=registry.k8s.io/pause:3.10
kubectl -n "$apps" create deployment ledger --image=registry.k8s.io/pause:3.10

helm install weirkey charts/weirkey -n "$ns" --wait --timeout 3m \
  --set image.repository=weirkey-server --set image.tag=smoke \
  --set secrets.WEIRKEY_BOOTSTRAP_ADMIN_TOKEN="$token" \
  --set "rbac.namespaces={$apps}"

kubectl -n "$ns" port-forward svc/weirkey 18000:8000 >/dev/null &
pf=$!
export WEIRKEY_API_URL=http://127.0.0.1:18000 WEIRKEY_TOKEN=$token
for _ in $(seq 30); do curl -fs "$WEIRKEY_API_URL/healthz" >/dev/null && break; sleep 1; done

# The pod reaches the API server in-cluster; kubectl here needs kind's published address.
server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
config=$(printf '{"in_cluster": true, "namespace": "%s", "server": "%s"}' "$apps" "$server")
wk() { uv run --no-sync weirkey "$@"; }
wk systems add staging-cluster --kind kubernetes --environment staging --config "$config"

req=$(wk ask "restart the payments pods in staging" --json)
id=$(jq -r .id <<<"$req")
status=$(jq -r .status <<<"$req")
[[ $status == approved ]] || { echo "expected approved, got $status: $req"; exit 1; }

wk credentials "$id" -o "$work/kubeconfig"
k() { kubectl --kubeconfig "$work/kubeconfig" -n "$apps" "$@"; }
k rollout restart deployment/payments
[[ $(k auth can-i patch deployment/ledger) == no ]] || { echo "grant reaches ledger"; exit 1; }
[[ $(k auth can-i delete deployment/payments) == no ]] || { echo "grant can delete"; exit 1; }

wk cancel "$id"
for _ in $(seq 30); do
  kubectl -n "$apps" get role "weirkey-$id" >/dev/null 2>&1 || break
  sleep 1
done
if kubectl -n "$apps" get role "weirkey-$id" >/dev/null 2>&1; then
  echo "access still present after cancel"; exit 1
fi
wk verify
echo "helm smoke test passed"
