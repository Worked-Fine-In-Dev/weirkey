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

Read access gets a short-lived credential instead:

```bash
weirkey credentials $REQ          # writes ./weirkey-<id>.kubeconfig (mode 600), shown once
export KUBECONFIG=./weirkey-<id>.kubeconfig
kubectl logs deployment/payments
```

For each such request Weirkey creates a ServiceAccount, Role, and RoleBinding named
`weirkey-<request id>` in the target namespace, then issues a bound token (TokenRequest API)
that expires with the approval. The Role names only the requested objects:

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
Weirkey's own identity needs to get and patch
deployments and `deployments/scale`, create and delete ServiceAccounts, Roles and RoleBindings,
create `serviceaccounts/token`, and get and list pods, `pods/log` and ReplicaSets.
