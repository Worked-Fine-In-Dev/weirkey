# GitHub Action

`actions/gate` makes a workflow ask Weirkey before it changes anything. The step submits a
request, waits for policy or a human to decide, and passes only if the request is approved. A
denial fails the step. If nobody decides within `timeout` seconds, or the job is cancelled, the
request is cancelled too, so a late approval can't grant access to a pipeline that has stopped.

```yaml
- uses: Worked-Fine-In-Dev/weirkey/actions/gate@v0.4.0   # pin a commit SHA in production
  with:
    api-url: https://weirkey.example.com
    token: ${{ secrets.WEIRKEY_TOKEN }}
    request: Deploy web ${{ github.sha }} to production
    system: ${{ vars.WEIRKEY_PROD_SYSTEM }}
    action: kubernetes.rollout_restart
    resources: |
      deployment/web
    timeout: "1800"          # default 3600
    # execute: "true"        # have Weirkey make the change; pass once it has
```

Give `system`, `action` and `resources` for the change the workflow makes, so the approval names
that change; the step fails if the approved scope differs. With `execute: "true"`, Weirkey makes
the change itself, so you may leave them out and let Weirkey propose the scope from `request`.
Without `execute`, a scope proposed from text could be a different change that policy allows,
for example a read in staging, so the step refuses to run without them. The
default justification links to the workflow run. Outputs are `request-id` and `status`, and the
decision goes in the job summary. Any other CI system can run the same check with the CLI:
`weirkey gate "deploy web" --system $SYS --action ... --resource ... --timeout 1800`, which
exits 0 only when the request is approved for that scope.
