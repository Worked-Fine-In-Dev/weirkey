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
| Production write or Terraform run (including `plan`), agent acting in production, IAM, delete, scale above 10 replicas, or write not on the low-risk list | require approval |
| Read-only verb (`get`, `list`, `describe`, `logs`, `read`, `plan`), or a low-risk write (`kubernetes.rollout_restart`, `kubernetes.scale`) outside production | allow |

A system counts as production unless its environment is one of `dev`, `development`, `test`,
`testing`, `qa`, `sandbox`, `staging`, `stage` or `local`, so a label like `prod-eu` gets the
production rules.

The requester can never approve their own request; the core enforces that regardless of policy.
Test policies with `opa test policies`.
