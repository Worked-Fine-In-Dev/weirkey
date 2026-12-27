# GitOps (Argo CD & Flux)

Weirkey includes two built-in connectors for Kubernetes GitOps application deployments — Helm
charts, Kustomize overlays, and plain manifests — without handing cluster or Argo CD credentials
to callers:

- **`argocd`**: approved `argocd.sync` and `argocd.rollback` on allowlisted Argo CD Applications.
- **`flux`**: approved `flux.reconcile`, `flux.suspend`, and `flux.resume` on Flux `HelmRelease`
  and `Kustomization` objects.

In both cases, your GitOps controller holds the cluster credentials and renders the charts or
manifests from Git/OCI. Weirkey triggers only the approved action on the approved objects and
records the revision and outcome in the evidence log.

## Argo CD (`kind: "argocd"`)

Enable with `WEIRKEY_CONNECTORS=argocd` (or leave unset to enable all built-ins). Set:

- `WEIRKEY_ARGOCD_URL`: your Argo CD server URL (use `https://` outside the cluster network).
- `WEIRKEY_ARGOCD_TOKEN`: token of a local Argo CD account whose RBAC allows only `get` and
  `sync` on the configured applications (for example `p, role:weirkey, applications, get, prod/payments, allow`
  and the same with `sync`).

### Register a system

```bash
weirkey system add prod-argocd --kind argocd --env prod --config '{
  "applications": ["payments", "web"],
  "project": "prod",
  "require_revision": true,
  "allow_prune": false
}'
```

| Config field | Required | Description |
|---|---|---|
| `applications` | Yes | Explicit allowlist of Argo CD Application names this system may sync or roll back. |
| `app_namespace` | No | Application namespace when Argo CD apps-in-any-namespace is enabled. |
| `project` | No | If set, Weirkey verifies `spec.project` matches before syncing or rolling back. |
| `require_revision` | No | Default `false`. When `true`, `argocd.sync` requires `params.revision`. |
| `allow_prune` | No | Default `false`. Must be `true` to permit `params.prune: true`. |
| `wait_seconds` | No | Default `600` (max `3600`). How long to wait for the sync operation to finish. |

### Actions

- **`argocd.sync`** on one or more `application/<name>` (or `app/<name>`):
  - Optional params: `revision` (Git SHA, branch, tag, or chart version), `prune` (boolean,
    requires `config.allow_prune: true`), `dry_run` (boolean), `wait_seconds`.
- **`argocd.rollback`** on one `application/<name>`:
  - Required param: `history_id` (integer ID from `status.history`).
  - Optional params: `prune`, `dry_run`, `wait_seconds`.

```bash
weirkey ask "sync payments to v2.4.1" \
  --system prod-argocd \
  --action argocd.sync \
  --resource application/payments \
  --param revision=v2.4.1
```

## Flux (`kind: "flux"`)

Enable with `WEIRKEY_CONNECTORS=flux` (or leave unset). Weirkey talks to the Kubernetes API
(in-cluster with `"in_cluster": true`, or via `WEIRKEY_KUBECONFIG` + optional `config.context`).

### Register a system

```bash
weirkey system add prod-flux --kind flux --env prod --config '{
  "namespace": "flux-system",
  "resources": ["helmrelease/payments", "kustomization/apps"],
  "in_cluster": true
}'
```

| Config field | Required | Description |
|---|---|---|
| `namespace` | No | Target namespace (default `"default"`). |
| `namespaces` | No | Explicit allowlist of namespaces a request may select via `params.namespace`. |
| `resources` | Yes | Explicit allowlist of `helmrelease/<name>` and `kustomization/<name>` objects this system may touch. |
| `api_versions` | No | Override CRD API versions (defaults: `helmrelease: "v2"`, `kustomization: "v1"`). |
| `in_cluster` | No | Use the pod's in-cluster Kubernetes config. |
| `context` | No | Kubeconfig context name when not running in-cluster. |
| `wait_seconds` | No | Default `600` (max `3600`). How long to wait for `Ready=True`. |

### Actions

Resources are `helmrelease/<name>` (or `hr/<name>`) and `kustomization/<name>` (or `ks/<name>`):

- **`flux.reconcile`**: patches `reconcile.fluxcd.io/requestedAt` and waits for `Ready=True`.
  Refuses suspended objects. Optional params: `namespace`, `wait_seconds`.
- **`flux.suspend`**: sets `spec.suspend: true` to pause reconciliation. Optional param: `namespace`.
- **`flux.resume`**: sets `spec.suspend: false` and reconciles (unless `params.reconcile: false`).
  Optional params: `namespace`, `reconcile`, `wait_seconds`.

```bash
weirkey ask "reconcile payments HelmRelease" \
  --system prod-flux \
  --action flux.reconcile \
  --resource helmrelease/payments
```

### Least-privilege RBAC (Helm chart)

Configure `rbac.fluxApps` in the Weirkey Helm chart so Weirkey receives only `get` and `patch`
on the exact named `HelmRelease` and `Kustomization` objects (no wildcards):

```yaml
rbac:
  fluxApps:
    - namespace: flux-system
      helmReleases: [payments]
      kustomizations: [apps]
```

## Policy

Both `argocd` and `flux` are in `connector_kinds` in the starter OPA policy (`starter-2`). All
five actions require human approval by default; customize `policies/weirkey/decision.rego` if
you want non-production syncs or reconciles to auto-allow.

## Security & trust boundaries

- **Controller blast radius:** Weirkey gates the trigger (`sync`, `rollback`, `reconcile`,
  `suspend`, `resume`); Argo CD and Flux hold the cluster credentials and render the manifests.
  Scope Argo CD `AppProject` destinations and resource whitelists, and assign each Flux
  `Kustomization` / `HelmRelease` a least-privilege `spec.serviceAccountName` rather than
  cluster-admin.
- **Pin immutable revisions for Argo CD:** When setting `require_revision: true`, pass a full
  Git commit SHA or immutable tag in `params.revision` rather than a mutable branch name so the
  revision cannot move between approval and execution.
- **Flux `patch` RBAC scope:** Kubernetes RBAC cannot limit `patch` on a `HelmRelease` or
  `Kustomization` to only the reconcile annotation or `spec.suspend` (the same trade-off as
  `rbac.restartableDeployments`). Both `config.resources` and `rbac.fluxApps` therefore require
  explicit resource names and reject wildcards.
