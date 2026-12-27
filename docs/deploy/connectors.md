# Choose connectors

A connector is the code that carries out approved requests on one kind of system. Weirkey has
eight built in, each named after the `kind` of the systems it serves:

| Connector    | Systems it serves |
|--------------|-------------------|
| `kubernetes` | [Restarts, scaling and scoped log access](../guides/kubernetes.md) |
| `terraform`  | [Plan-checked runs on your Terraform runners](../guides/terraform.md) |
| `argocd`     | [Approved Argo CD Application syncs and rollbacks (Helm, Kustomize, YAML)](../guides/gitops.md#argo-cd-kind-argocd) |
| `flux`       | [Approved Flux HelmRelease and Kustomization reconcile, suspend, and resume](../guides/gitops.md#flux-kind-flux) |
| `ack`        | [AWS resources through ACK](../guides/cloud-controllers.md) |
| `aso`        | [Azure resources through Azure Service Operator](../guides/cloud-controllers.md) |
| `kcc`        | [Google Cloud resources through Config Connector](../guides/cloud-controllers.md) |
| `crossplane` | [Any cloud through Crossplane providers and Compositions](../guides/cloud-controllers.md#crossplane) |

Set `WEIRKEY_CONNECTORS` to the ones you use. The others aren't loaded: their code isn't
imported, their routes aren't served, and the server refuses to register their systems.

```bash
WEIRKEY_CONNECTORS=kubernetes,terraform:github-actions,terraform:atlantis
```

- `terraform` enables every Terraform runner; `terraform:<runner>` enables only that one. The
  runner names are the `config.runner` values in the [Terraform guide](../guides/terraform.md).
- Names are separated by commas or spaces. An unknown name stops the server at startup.
- Unset, every built-in connector is enabled, as in earlier releases. Set to an empty string,
  none is: Weirkey still takes, decides and records requests, but carries none out.

Systems of a `kind` no connector serves can still be registered, asked for and approved, for
example to gate a deploy with the [GitHub Action](../guides/github-action.md).

## Common setups

| You want                                  | `WEIRKEY_CONNECTORS`                  |
|-------------------------------------------|---------------------------------------|
| Short-lived Kubernetes access and restarts | `kubernetes`                         |
| Approved Argo CD or Flux GitOps deploys   | `argocd` or `flux`                    |
| Approved Terraform runs from GitHub Actions | `terraform:github-actions`          |
| Approved Terraform runs on HCP Terraform  | `terraform:hcp-terraform`             |
| AWS resources through ACK and Argo CD     | `ack`                                 |
| Platform APIs through Crossplane          | `crossplane`                          |
| Approvals and evidence only, such as a CI gate | `""` (empty)                     |

## Check what's enabled

`weirkey-server connectors` prints every connector and whether the current configuration
enables it, without starting the server:

```console
$ WEIRKEY_CONNECTORS=kubernetes,terraform:flux weirkey-server connectors
kubernetes   enabled
terraform    enabled (runners: flux)
argocd       off
flux         off
ack          off
aso          off
kcc          off
crossplane   off
```

A running server lists its enabled connectors at `GET /v1/connectors`, for admins only, because it names the installed plugin packages and
their versions.

## Helm

The chart's `connectors` value sets `WEIRKEY_CONNECTORS`:

```bash
helm upgrade --install weirkey oci://ghcr.io/worked-fine-in-dev/charts/weirkey -n weirkey \
  --reuse-values --set 'connectors={kubernetes,terraform:github-actions}'
```

The chart's permissions are already opt-in: `rbac.namespaces` for `kubernetes`,
`rbac.tektonNamespaces`, `rbac.argoNamespaces` and `rbac.fluxTerraforms` for those Terraform
runners, `rbac.fluxApps` for the `flux` connector, and `rbac.cloudResources` and
`rbac.gitopsCloudResources` for `ack`, `aso`, `kcc` and `crossplane`.
Set only the ones for the connectors you enable.

## Existing systems

Disabling a connector doesn't delete its systems or their evidence. Requests on them can still
be asked for, approved and audited, but carrying one out fails with "no connector for systems
of kind ... is enabled here" until the connector is enabled again. While a request on one of
its systems holds credentials Weirkey hasn't revoked yet, or still has access left behind by a
failed or cancelled issue to remove, the server refuses to start without that connector,
because it couldn't remove that access. Keep the connector enabled until those requests are
cancelled or expire and Weirkey has removed the access.

## Connectors from other packages

A Python package can add a connector through the `weirkey_server.connectors` entry point group.
The entry point's name is the system kind it serves, and its value a callable that takes the
server's `Settings` and session factory and returns an executor (see `Executor` in
`weirkey_server.execution`):

```toml
[project.entry-points."weirkey_server.connectors"]
acme = "acme_weirkey:AcmeExecutor"
```

Install it next to `weirkey-server` and add `acme` to `WEIRKEY_CONNECTORS`; it isn't loaded
otherwise. A plugin can't replace a built-in connector. This interface may change before
Weirkey 1.0.
