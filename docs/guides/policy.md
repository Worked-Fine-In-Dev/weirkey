# Policy

Set `WEIRKEY_OPA_URL` and Weirkey asks OPA for `data.weirkey.decision` on every scoped request.
The policy must return `{"outcome": "allow" | "require_approval" | "deny", "reasons": [...],
"version": "..."}`. If OPA is unreachable or returns anything else, the request is rejected
with HTTP 503 and nothing is recorded (fail closed). Without `WEIRKEY_OPA_URL`, every request
needs human approval.

The starter pack in [`policies/weirkey`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/policies/weirkey/decision.rego):

| Rule                                                          | Outcome            |
|---------------------------------------------------------------|--------------------|
| No target system, wildcard resource, or duration over the cap (1h prod, 8h otherwise) | deny |
| Production write or Terraform run (including `plan`), agent acting in production, IAM, delete, scale outside 1..10 replicas, write not on the low-risk list, or any action on a system of a kind no built-in connector serves | require approval |
| A read (`kubernetes.pods.logs` on a `kubernetes` system, `terraform.plan` on a `terraform` system), or a low-risk write (`kubernetes.rollout_restart`, `kubernetes.scale` on a `kubernetes` system) outside production | allow |

Optional knobs in `decision.rego` (all default to the behavior above):

| Setting | Default | What it controls |
|---|---|---|
| `min_auto_replicas` / `max_auto_replicas` | `1` / `10` | Replica bounds for auto-allowed `kubernetes.scale` outside production. Set `min_auto_replicas := 0` to allow scale-to-zero without approval. |
| `prod_read_outcome` | `"allow"` | Outcome for human read-only requests (such as `kubernetes.pods.logs`) in production. Set to `"require_approval"` or `"deny"` if production logs may contain PII or secrets. |
| `max_auto_resources` / `max_auto_resources_outcome` | `0` / `"require_approval"` | Cap on `count(scope.resources)` for auto-allowed low-risk writes (`0` = no cap). Set a positive number and choose `"require_approval"` or `"deny"`. |

Reads and low-risk writes are exact action names, listed by system kind in `read_only_actions`
and `low_risk_actions`. The requester chooses the action name, so the policy never judges it
by its words: `deploy.read` or `kubernetes.deploy.get` needs approval like any other change.
To let a read through on your own connector or on a system kind no connector serves (one used
only to gate a pipeline), add its exact action under that kind in `read_only_actions`.

A system counts as production unless its environment is one of `dev`, `development`, `test`,
`testing`, `qa`, `sandbox`, `staging`, `stage` or `local`, so a label like `prod-eu` gets the
production rules.

The requester can never approve their own request; the core enforces that regardless of policy.
Test policies with `opa test policies`.
