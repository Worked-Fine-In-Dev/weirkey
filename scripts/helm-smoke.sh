#!/usr/bin/env bash
# Install the chart into a kind cluster and walk two requests end to end, both auto-approved
# by the starter policy: Weirkey restarts a deployment itself, then a log credential reads only
# that deployment's pods until it is cancelled.
# Needs: kind, kubectl, helm, docker, uv. Usage: scripts/helm-smoke.sh [kind cluster name]
set -euo pipefail
cluster=${1:-weirkey}
ns=weirkey-smoke
apps=weirkey-smoke-apps
access=$ns-access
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
for n in "$ns" "$apps" "$access"; do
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
kubectl -n "$apps" create deployment payments --image=registry.k8s.io/pause:3.10.2
kubectl -n "$apps" create deployment ledger --image=registry.k8s.io/pause:3.10.2

helm install weirkey charts/weirkey -n "$ns" --wait --timeout 3m \
  --set image.repository=weirkey-server --set image.tag=smoke --set image.digest= \
  --set secrets.WEIRKEY_BOOTSTRAP_ADMIN_TOKEN="$token" \
  --set secrets.WEIRKEY_EVIDENCE_KEY="$(openssl rand -hex 32)" \
  --set "rbac.namespaces={$apps}" --set "rbac.restartableDeployments={payments}"
created+=("$access")

# Only the api container holds Weirkey's ServiceAccount token; OPA gets none.
sa=/var/run/secrets/kubernetes.io/serviceaccount
pod_json=$(kubectl -n "$ns" get pods -l app.kubernetes.io/instance=weirkey -o json)
mounts() { jq -r --arg c "$1" '.items[0].spec.containers[] | select(.name == $c) | .volumeMounts[]?.mountPath' <<<"$pod_json"; }
[[ $'\n'$(mounts opa) != *$'\n'$sa* ]] || { echo "the opa container has a ServiceAccount token mount"; exit 1; }
[[ $'\n'$(mounts api)$'\n' == *$'\n'$sa$'\n'* ]] || { echo "the api container has no ServiceAccount token mount"; exit 1; }

# Weirkey can't mint tokens outside its access namespace, nor patch deployments not named.
as=system:serviceaccount:$ns:$(kubectl -n "$ns" get deployment/weirkey -o jsonpath='{.spec.template.spec.serviceAccountName}')
can() { kubectl auth can-i --as="$as" "$@"; }
for n in "$apps" "$ns"; do
  [[ $(can create serviceaccounts/token -n "$n") == no ]] || { echo "Weirkey can mint tokens in $n"; exit 1; }
  [[ $(can create serviceaccounts -n "$n") == no ]] || { echo "Weirkey can create ServiceAccounts in $n"; exit 1; }
done
[[ $(can create serviceaccounts/token -n "$access") == yes ]] || { echo "Weirkey can't mint tokens in $access"; exit 1; }
[[ $(can patch deployment/ledger -n "$apps") == no ]] || { echo "Weirkey can patch ledger"; exit 1; }
[[ $(can patch deployment/payments -n "$apps") == yes ]] || { echo "Weirkey can't patch payments"; exit 1; }

kubectl -n "$ns" port-forward svc/weirkey 18000:8000 >/dev/null &
pf=$!
export WEIRKEY_API_URL=http://127.0.0.1:18000 WEIRKEY_TOKEN=$token
for _ in $(seq 30); do curl -fs "$WEIRKEY_API_URL/healthz" >/dev/null && break; sleep 1; done

# The pod reaches the API server in-cluster; kubectl here needs kind's published address.
server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
config=$(printf '{"in_cluster": true, "namespace": "%s", "server": "%s"}' "$apps" "$server")
wk() { uv run --no-sync weirkey "$@"; }
wk systems add staging-cluster --kind kubernetes --environment staging --config "$config"

ask() {
  req=$(wk ask "$1" --json)
  id=$(jq -r .id <<<"$req")
  status=$(jq -r .status <<<"$req")
  [[ $status == approved ]] || { echo "expected approved, got $status: $req"; exit 1; }
}

# Weirkey restarts the deployment itself; no credential is handed out.
ask "restart the payments pods in staging"
[[ $(wk execute "$id" --json | jq -r .status) == completed ]] || { echo "restart failed"; exit 1; }
at='{.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}'
[[ -n $(kubectl -n "$apps" get deployment/payments -o jsonpath="$at") ]] || {
  echo "payments was not restarted"; exit 1
}

# Log access gets a short-lived credential scoped to payments' pods.
kubectl -n "$apps" rollout status deployment/payments --timeout 2m
ask "show the logs for the payments pods in staging"
wk credentials "$id" -o "$work/kubeconfig"
kubectl -n "$access" get serviceaccount "weirkey-$id" >/dev/null
k() { kubectl --kubeconfig "$work/kubeconfig" -n "$apps" "$@"; }
pod=$(kubectl -n "$apps" get pods -l app=payments --field-selector status.phase=Running -o name | head -1)
k logs "$pod" >/dev/null
[[ $(k auth can-i patch deployment/payments) == no ]] || { echo "log grant can patch"; exit 1; }
[[ $(k auth can-i get deployment/ledger) == no ]] || { echo "grant reaches ledger"; exit 1; }

wk cancel "$id"
for _ in $(seq 30); do
  kubectl -n "$apps" get role "weirkey-$id" >/dev/null 2>&1 || break
  sleep 1
done
if kubectl -n "$apps" get role "weirkey-$id" >/dev/null 2>&1 ||
  kubectl -n "$access" get serviceaccount "weirkey-$id" >/dev/null 2>&1; then
  echo "access still present after cancel"; exit 1
fi
wk verify
echo "helm smoke test passed"
