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
By default Weirkey only changes objects labelled `app.kubernetes.io/managed-by: weirkey` (added
automatically when Weirkey creates an object), so resources managed by another tool or by hand are
refused. To adopt existing CRDs without re-tagging them, set `config.managed_labels` on the system
to match your existing labels (for example `{"team": "payments"}`). An `ACK.Terminal` condition
fails the request with ACK's message. If the resource isn't ready by `wait_seconds` (or the end of the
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
every object. `managed_labels` (optional, defaults to `{"app.kubernetes.io/managed-by": "weirkey"}`)
sets the label(s) existing objects must match before Weirkey will modify or delete them, and applies
those labels to objects Weirkey creates; it must be a non-empty map so ownership checks cannot be
turned off. Requests can't set annotations, since ACK reads them for the region, the AWS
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
`<project>.svc.id.goog` is refused, in a reference or any other string. Many Google APIs also
take a bare project ID, so any field named `projectId`, `project` or `projectNumber` (or
`project_id`) at any depth, such as the `projectId` of a `BigQueryDataset`'s `access` entries,
must hold the system's project ID or `config.project_number` (or `projects/<that>`). BigQuery
table names in `table` fields (a Pub/Sub subscription's `bigqueryConfig.table`) and in the
`query` fields of BigQuery kinds (a `BigQueryTable`'s `view.query`) are checked too:
`` `acme-prod.payments.ledger` ``, `` `acme-prod`.payments ``, `[acme-prod:payments.ledger]` and
any other `<a>.<b>.<c>` whose first part isn't the system's project are refused, so qualify
tables in your own project with its ID, and reach struct fields through an alias as `(t.a).b`.
Kinds that run SQL, a job or code from the spec can't be applied unless the system's config
lists them in `allow_job_kinds`, even when they are in `kinds`:

- BigQuery jobs and data transfers: `bigqueryjobs.bigquery.cnrm.cloud.google.com` and
  `bigquerydatatransferconfigs.bigquerydatatransfer.cnrm.cloud.google.com`.
- Dataflow and Dataproc: `dataflowjobs.dataflow.cnrm.cloud.google.com`,
  `dataflowflextemplatejobs.dataflow.cnrm.cloud.google.com`,
  `dataprocclusters.dataproc.cnrm.cloud.google.com` and
  `dataprocworkflowtemplates.dataproc.cnrm.cloud.google.com`.
- Compute Engine VMs and templates, whose startup scripts run as the VM's service account:
  `computeinstances.compute.cnrm.cloud.google.com`,
  `computeinstancetemplates.compute.cnrm.cloud.google.com` and
  `computeregioninstancetemplates.compute.cnrm.cloud.google.com`.
- Cloud Run and Cloud Functions: `runservices.run.cnrm.cloud.google.com`,
  `runjobs.run.cnrm.cloud.google.com`,
  `cloudfunctionsfunctions.cloudfunctions.cnrm.cloud.google.com` and
  `cloudfunctions2functions.cloudfunctions2.cnrm.cloud.google.com`.
- Scheduled and triggered calls: `cloudschedulerjobs.cloudscheduler.cnrm.cloud.google.com`,
  `workflowsworkflows.workflows.cnrm.cloud.google.com` and
  `cloudbuildtriggers.cloudbuild.cnrm.cloud.google.com`.

SQL can build a table name at run time (`EXECUTE IMMEDIATE`), or name another project without a
`-` (`DELETE FROM acmeprod.payments`), and a job or program reaches whatever its service account
can (a default account, such as Compute Engine's, when the spec names none), so no check of the
spec keeps it in one project. List them only for a system whose Config Connector identity, and
every service account in its project, reach nothing outside it.

Service accounts pick whose access a resource's code runs with, so a request may name only the
service account emails listed in the system's `config.allow_service_accounts`, e.g.
`["app@acme-weirkey.iam.gserviceaccount.com"]`, anywhere in the spec outside `labels`, `tags` and
`annotations`. That includes accounts in the system's own project, Config Connector's own
account and Google's service agents (`service-<number>@gcp-sa-pubsub.iam.gserviceaccount.com`):
any other text with `gserviceaccount.com` in it is refused. A reference to a service account
(a `serviceAccountRef`, or any reference of kind `IAMServiceAccount`) must be
`{"external": "<listed email>"}` or `{"external": "projects/<project>/serviceAccounts/<listed email>"}`:
one by `name`, which stands for whatever account an `IAMServiceAccount` object has, or by numeric
account ID, is refused. So are fields named for a service account (`serviceAccountEmail`, say),
IAM members `serviceAccount:<x>` and paths `serviceAccounts/<x>` that hold anything but a
listed email. Listing an account never allows one from another project. Never list Config
Connector's account, or one with rights outside the project. If `kinds` includes
`iamserviceaccounts.iam.cnrm.cloud.google.com`, a request can take over an existing account of
the project by creating an object with its name; so keep powerful accounts out of the project. A system's
config can't be changed, so to add either setting to an existing system, register a new one under
a new name and move agents and pipelines to it ([Upgrading](../upgrading.md#cloud-resources)).
A `projectRef`, or a reference of kind `Project`, must be
`{"external": "<the system's project>"}`. IAM objects' `resourceRef` must name an object in the namespace, or carry an `external` with the system's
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

## Crossplane

Systems of kind `crossplane` create, change and delete resources through
[Crossplane](https://docs.crossplane.io/), with actions `crossplane.apply` and
`crossplane.delete`. Crossplane's providers hold the cloud credentials, so one connector covers
every cloud and service they support. It serves three kinds of namespaced types, which Weirkey
tells apart by their CRD's category:

- **Composite resources** (Crossplane v2): your platform team's own APIs, such as a
  `PostgresInstance` with `size: small`. Approvers review that short spec instead of the cloud
  resources it expands into.
- **Claims** (Crossplane v1, from `apiextensions.crossplane.io/v1` XRDs with `claimNames`).
- **Managed resources** (Crossplane v2), such as `buckets.s3.aws.m.upbound.io`.

```bash
weirkey request --system platform-staging --action crossplane.apply \
  --resource postgresinstances.platform.example.org/orders-db \
  --param 'spec={"size": "small", "region": "eu-west-1"}'
weirkey execute $REQ    # after approval; waits until Crossplane reports Ready and Synced
```

Each system's `config`:

```json
{"namespace": "orders", "kinds": ["postgresinstances.platform.example.org"],
 "compositions": {"postgresinstances.platform.example.org": "postgres-aws"},
 "provider_config": {"kind": "ProviderConfig", "name": "staging"}}
```

`kinds`, `annotations`, `wait_seconds`, ownership and RBAC work as for `ack`. Crossplane's API
groups are your own, so `kinds` is the only list of what requests may create.

- **The Composition is the system's choice.** `compositions` names the Composition of each
  composite or claim type, and a type without one is refused. Weirkey sets it with
  `compositionUpdatePolicy: Manual`, so an object stays on the Composition revision Crossplane
  first gave it, and a later edit of the Composition doesn't change it. A new object gets the
  Composition's latest revision when Weirkey creates it, so an edit made between approval and
  execution does apply to it. To rule that out, pin a revision with `composition_revisions`, a
  map from type to the name of one of its Composition's revisions (`kubectl get
  compositionrevisions`). The evidence
  records the Composition Crossplane used as `composition`, which differs from the configured
  one if the XRD enforces another, and for composite resources the revision as
  `composition_revision`. A claim's revision is on its composite resource.
- **So are the credentials.** Managed resources get the system's `provider_config` as
  `providerConfigRef`. A managed resource type is refused without one, so a request can't fall
  back to the `default` ClusterProviderConfig. Composite resources and claims get their
  credentials from the Composition, so keep provider configs out of your XRDs' schemas.
- **Give the provider configs an account that holds only what Weirkey creates.** Many
  providers use the object's name as the cloud resource's name, so in a shared account a create
  could take over an existing resource and a later delete would remove it.
- **List only types whose spec stays in its lane.** Types such as provider-kubernetes's
  `Object`, provider-helm's `Release` or provider-terraform's `Workspace` create whatever their
  spec says with their provider's credentials, cluster RBAC included, so approving one approves
  that much.
- **Requests set only the resource's own fields.** A spec can't set `crossplane`,
  `compositionRef`, `compositionSelector`, `compositionRevisionRef`,
  `compositionRevisionSelector`, `compositionUpdatePolicy`, `compositeDeletePolicy`,
  `resourceRef`, `resourceRefs`, `claimRef`, `managementPolicies`, `deletionPolicy`,
  `writeConnectionSecretToRef` or `publishConnectionDetailsTo`. Any field at any depth whose
  name contains `providerConfig` is refused, as is a `...Ref`, `...Refs` or `...Selector` with
  another `namespace`. `tags`, `labels` and `annotations` maps are free text and aren't checked.
- **Annotations come only from the system, and never `crossplane.io/` ones.** A
  `crossplane.io/external-name` in the system's config would make every object take over the
  same existing cloud resource, so it's refused.
- **Paused objects** (`crossplane.io/paused: "true"`) are refused: Crossplane wouldn't apply
  their spec or delete them.

A request is done when both `Ready` and `Synced` are `True` and report its generation as
observed. If your Crossplane version doesn't report observed generations, requests complete
with `"ready": false`. Crossplane keeps
retrying errors, so a request that isn't ready by `wait_seconds` (or the end of the approval
window) completes with `"ready": false`. A delete of a managed resource whose
`managementPolicies` leave out `Delete`, or whose `deletionPolicy` is `Orphan`, records
`"cloud_resource_kept": true`. A delete is done only once the resources an object composed are
gone. Weirkey deletes composite resources with foreground propagation, unless their
Composition's deletion policy is `Foreground` or `Pipeline`, which already wait; it gives claims
`compositeDeletePolicy: Foreground`. With `gitops`, Argo CD prunes with foreground propagation,
which skips a `Pipeline` policy's steps unless the application sets
`PrunePropagationPolicy=background`. Their own policies decide whether the cloud resources go too, so check the
managed resources' policies in your Compositions.

## Cloud resources through GitOps (Argo CD)

If Argo CD manages the cluster, give an `ack`, `aso`, `kcc` or `crossplane` system a `gitops` config. Weirkey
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
