# Cloud resources

## Cloud resources through Kubernetes (ACK)

Systems of kind `ack` create, change and delete AWS resources through
[AWS Controllers for Kubernetes](https://aws-controllers-k8s.github.io/community/). The ACK
controller holds the AWS credentials; Weirkey writes its custom resources, exactly as approved,
and hands out nothing:

```bash
weirkey request --system aws-staging --action aws.apply \
  --resource buckets.s3.services.k8s.aws/payments-logs \
  --param 'spec={"name": "acme-payments-logs"}'
weirkey execute $REQ    # after approval; waits until ACK reports the bucket ready
```

| Action       | Resources                          | Params             | Weirkey does                                     |
|--------------|------------------------------------|--------------------|--------------------------------------------------|
| `aws.apply`  | one `<plural>.<group>/<name>`      | `spec` (needed)    | server-side applies the object with exactly that spec, then waits for `Ready` (or `ACK.ResourceSynced`) |
| `aws.delete` | one or more `<plural>.<group>/<name>` |                 | deletes the objects, then waits for ACK to delete the AWS resources |

Approvers see the whole spec, and policy can check it via `input.request.scope.params.spec`.
Weirkey only changes objects it created (labelled `app.kubernetes.io/managed-by: weirkey`), so
resources managed by GitOps or by hand are refused. An `ACK.Terminal` condition fails the
request with ACK's message. If the resource isn't ready by `wait_seconds` (or the end of the
approval window), the request still completes, recording `"ready": false`. If something else
changes the spec before it's ready, it records `superseded_by_generation` instead. A delete of
an object with ACK's `retain` deletion policy records `"cloud_resource_kept": true`. Cancelling
a request while it deletes several objects stops it before the next one: the evidence records
which were deleted (`resources`) and which were left (`not_started`). A delete already sent to
Kubernetes isn't undone.

Each system's `config`:

```json
{"context": "kind-weirkey", "namespace": "cloud", "kinds": ["buckets.s3.services.k8s.aws"],
 "annotations": {"services.k8s.aws/region": "eu-west-1"}, "wait_seconds": 600}
```

`kinds` lists the resource types requests may use; anything else is refused. `annotations` go on
every object. Requests can't set annotations, since ACK reads them for the region, the AWS
account and adopting existing resources. `context`, `in_cluster`, `namespace` and `namespaces`
work as for `kubernetes` systems. Weirkey's own identity needs get, create, patch and delete on
those resource types (the Helm chart's `rbac.cloudResources`).

## Azure resources through Kubernetes (ASO)

Systems of kind `aso` do the same for Azure through
[Azure Service Operator v2](https://azure.github.io/azure-service-operator/), with actions
`azure.apply` and `azure.delete` and API groups ending in `.azure.com`:

```bash
weirkey request --system azure-staging --action azure.apply \
  --resource resourcegroups.resources.azure.com/payments \
  --param 'spec={"location": "westeurope"}'
```

Config, ownership, `wait_seconds` and RBAC work as for `ack`, e.g.
`"kinds": ["resourcegroups.resources.azure.com"]`. A `Ready` condition with severity `Error`
fails the request with ASO's message; `Warning` means ASO is still retrying, so Weirkey keeps
waiting. Requests can't set annotations, since ASO reads them for credentials and the reconcile
policy. Weirkey sets `serviceoperator.azure.com/reconcile-policy: manage` on every new object, so
ASO's cluster-wide default reconcile policy can't make "deleted" in the evidence untrue. To keep
Azure resources when their object is deleted, set the annotation to `detach-on-delete` in the
system's `config.annotations`; deletes then record `"cloud_resource_kept": true`. Updates keep
a policy someone set on an existing object, unless `config.annotations` sets one. Weirkey never
applies to an object annotated `skip`, and refuses to delete one without a reconcile policy.

ASO manages, and on delete removes, whatever Azure resource a spec points at, and takes over one
that already exists. So specs can't point anywhere the approver doesn't see: `spec.owner` must
be `{"name": ...}`, an object in the request's namespace (never an `armId`); `spec.azureName` is
refused unless the system's config sets `"allow_azure_name": true`, so the Azure name is the
object's name; and the `armId` of any other reference (a `...Reference` field, or a list or
map in a `...References` field), and any ARM ID (`/subscriptions/<GUID>/...`) in any string outside
`tags`, `labels` and `annotations`, must lie under one of the ARM IDs in the system's
`config.arm_scopes`, each naming at least a subscription, e.g.
`["/subscriptions/<id>/resourceGroups/staging"]` (none are allowed without it). Give ASO an identity that reaches only the subscription or resource groups
the system is for.

## Google Cloud resources through Kubernetes (Config Connector)

Systems of kind `kcc` do the same for Google Cloud through
[Config Connector](https://cloud.google.com/config-connector/docs/overview), with actions
`gcp.apply` and `gcp.delete` and API groups ending in `.cnrm.cloud.google.com`:

```bash
weirkey request --system gcp-staging --action gcp.apply \
  --resource storagebuckets.storage.cnrm.cloud.google.com/acme-payments-logs \
  --param 'spec={"location": "EU"}'
```

Config, ownership, `wait_seconds` and RBAC work as for `ack`. Each system covers one Google
project, set with the `cnrm.cloud.google.com/project-id` annotation in its `annotations`;
Weirkey refuses systems without one. Requests can't name another project, folder or
organization anywhere in the spec: `folderRef` and `organizationRef` are refused at any depth,
as is any reference (a `...Ref` or `...Refs` field) whose `external` names
another project, a folder or an organization, or whose `namespace` is another namespace, as is
any other string (a KafkaConnect `secretPaths` entry, say) with a `projects/<id>` path for
another project or a `folders/<number>` or `organizations/<number>` path, outside `labels`,
`tags` and `annotations` maps (images, `projects/<id>/global/images/...`, are allowed from
Google's public image projects such as `debian-cloud` and from those listed in the system's
`config.image_projects`, except in IAM `resourceRef`s). Google writes some paths with the project number
(`projects/123456789/...`); those are refused unless the system's config sets
`"project_number": "123456789"`; so are folder or organization annotations in the system's config. Service
accounts and workload identity pools name their project too, so any other project's service
account email (`x@acme-prod.iam.gserviceaccount.com`, or a Google service agent such as
`service-<number>@gcp-sa-pubsub.iam.gserviceaccount.com` for another project number) or
`<project>.svc.id.goog` is refused, in a reference or any other string. A `projectRef`, or a
reference of kind `Project`, must be `{"external": "<the system's project>"}`. IAM objects'
`resourceRef` must name an object in the namespace, or carry an `external` with the system's
project in it; a bare global name, such as a bucket's, could be in any project. Other
references with a bare `external` (no project path or service account) are refused too, unless
the system's config lists the field in `allow_bare_refs`, e.g. `["networkRef"]` for a network
that resolves in the resource's own project; never list a field, such as `bucketRef`, that
takes a global name. `resourceID`
is refused unless the system's config sets `"allow_resource_id": true`, so the cloud name is
the object's name. Some resources, such as `BigQueryConnectionConnection`,
ignore the annotation and take their project from `projectRef` or, without one, from the
namespace; so give those a `projectRef`, and annotate the namespace with the same project. Use a Google project that holds only
what Weirkey creates. Config Connector takes over an existing resource with the same name, so
in a shared project a create could adopt someone else's resource and a later delete would remove
it. A `Ready=False` condition with reason `ManagementConflict` or
`DependencyInvalid` fails the request; other reasons, such as `UpdateFailed`, mean Config
Connector is still retrying, so Weirkey keeps waiting. A delete with deletion policy `abandon`
records `"cloud_resource_kept": true`.

## Cloud resources through GitOps (Argo CD)

If Argo CD manages the cluster, give an `ack`, `aso` or `kcc` system a `gitops` config. Weirkey
then never writes to the cluster: it commits the approved object to the GitOps repository, and
Argo CD applies it.

```json
{"namespace": "cloud", "kinds": ["buckets.s3.services.k8s.aws"],
 "gitops": {"repo": "https://github.com/acme/gitops.git", "branch": "main",
            "path": "clusters/prod/weirkey", "argocd": {"application": "prod-cloud"}}}
```

After approval, for each resource:
1. Weirkey checks that the Argo CD application deploys `path` of `repo`, as a plain directory
   source with `directory: {recurse: true}` (Weirkey's files are in subdirectories, which Helm,
   Kustomize and non-recursive directory sources don't read), and refuses otherwise.
2. It commits `<path>/<namespace>/<plural>.<group>/<name>.json` to `branch`, or removes the
   file for a delete. It changes only files it wrote, labelled as for objects it creates.
3. It asks Argo CD to sync only that object, at that commit. A delete prunes only that object.
   An application with automated sync is synced to its own target revision instead, and must
   track `branch`.
4. It waits for the controller's outcome, as without GitOps. A failed Argo CD sync of the
   commit fails the request with Argo CD's message. The result records the commit. The file
   carries a `weirkey.dev/spec-sha256` annotation, so Weirkey only reads the outcome of an object
   applied from that commit.

`path` must be a directory only Weirkey writes to, inside the application's source path. Keep
the application's other files out of it. `argocd.app_namespace` names the application's
namespace when Argo CD has [applications in any namespace](https://argo-cd.readthedocs.io/en/stable/operator-manual/app-any-namespace/)
turned on.

What Weirkey needs:
- **Git:** `WEIRKEY_GITOPS_TOKEN`, a token that may push to `branch` of that one repository. A
  protected branch that requires pull requests would block it. Weirkey's commits are the
  approved change, so allow only this token to push without one, or use a repository only
  Weirkey writes to.
- **Argo CD:** `WEIRKEY_ARGOCD_URL` and `WEIRKEY_ARGOCD_TOKEN`, the token of a local account
  whose RBAC allows only `get` and `sync` on the configured applications, for example
  `p, role:weirkey, applications, get, prod/prod-cloud, allow` and the same with `sync`. Use an
  `https://` URL; a plain `http://` one sends the token unencrypted, so use it only for an Argo
  CD server reached inside the cluster's network.
- **Kubernetes:** `get` on the resource types, to read the outcome (the Helm chart's
  `rbac.gitopsCloudResources`). It never needs create, patch or delete.
