# Kubernetes executor

Once a request on a `kubernetes` system is `approved`, the requester (or the agent, or the human
it acts for) carries it out. Restarts and scaling are done by Weirkey itself, exactly as approved,
and no credentials are handed out:

```bash
weirkey execute $REQ              # restarts payments; the request is then completed
```

Kubernetes RBAC can't limit a deployment patch to the restart annotation or a replica count, so
a token for these would let its holder change the image, command or anything else in the
deployment. Weirkey makes only the approved change and records it (`action.executed`):

| Action                       | Resources           | Params              | Weirkey does                                       |
|------------------------------|---------------------|---------------------|----------------------------------------------------|
| `kubernetes.rollout_restart` | `deployment/<name>` |                     | sets `kubectl.kubernetes.io/restartedAt`, like `kubectl rollout restart` |
| `kubernetes.scale`           | `deployment/<name>` | `replicas` (needed) | sets the replica count; policy can cap it via `input.request.scope.params.replicas` |

Cancelling a request while it changes several deployments stops it before the next one: the
evidence records which were changed (`deployments`) and which were left (`not_started`).

Read access gets a short-lived credential instead:

```bash
weirkey credentials $REQ          # writes ./weirkey-<id>.kubeconfig (mode 600), shown once
export KUBECONFIG=./weirkey-<id>.kubeconfig
kubectl logs pod/payments-7d9f8-abcde   # a pod `weirkey credentials` lists
```

The credential can't list pods, so `weirkey credentials` prints the pods it can read (the API
returns them as `resources`). `kubectl logs deployment/payments` doesn't work with it.

For each such request Weirkey creates a Role and RoleBinding named `weirkey-<request id>` in the
target namespace and a ServiceAccount of that name in the access namespace (below), then issues
a bound token (TokenRequest API) that expires with the approval. The Role names only the
requested objects:

| Action                 | Resources                         | Allows                                                                    |
|------------------------|-----------------------------------|---------------------------------------------------------------------------|
| `kubernetes.pods.logs` | `deployment/<name>`, `pod/<name>` | `get` on those pods and their logs (a deployment's pods are resolved at issue time) |

Other actions and kinds are refused. When the request is cancelled or `expires_at` passes, a
background sweeper deletes all three objects, so access stops at once and the token stops
authenticating shortly after. The kubeconfig is never stored; the request keeps only what was
created, and the evidence log records the status changes, `credential.issued`, and
`credential.revoked`.

Each system's `config` picks the cluster and namespace:

```json
{"context": "kind-weirkey", "namespace": "apps", "namespaces": ["apps", "shop"]}
```

`context` selects a context in `WEIRKEY_KUBECONFIG` (or `~/.kube/config`); `"in_cluster": true`
uses the pod's ServiceAccount instead. Requests run in `namespace` (default `default`); a
request may pick another with `params.namespace` only if it is listed in `namespaces`. Policy
judges a request by its system, so give production namespaces their own production system.

Request ServiceAccounts go in the system's `access_namespace`, or for `in_cluster` systems in
`WEIRKEY_KUBERNETES_ACCESS_NAMESPACE` (the Helm chart sets it), else in the target namespace.
Use a namespace that holds nothing else: whoever may create `serviceaccounts/token` in a
namespace can act as any ServiceAccount there, so Weirkey should hold that right only in its
access namespace. Weirkey's own identity needs, in the target namespaces, to get deployments
and patch the ones it restarts (name them: a patch can change the pod template), get and patch `deployments/scale`, create and delete Roles and RoleBindings, and get
and list pods, `pods/log` and ReplicaSets; in the access namespace, to create and delete
ServiceAccounts and create `serviceaccounts/token`.
