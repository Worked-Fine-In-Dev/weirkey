# CLI

`pip install weirkey` (or `uv sync` in a checkout) installs a `weirkey` command that talks to the API. Set `WEIRKEY_API_URL` (default
`http://localhost:8000`) and `WEIRKEY_TOKEN`; add `--json` to any command for raw output.

```bash
weirkey ask "restart the payments deployment in staging"         # AI proposes the scope
weirkey ask "scale checkout" --system $SYS --action kubernetes.scale \
  --resource deployment/checkout --param replicas=3                # or give it yourself
weirkey scope $REQ --system $SYS --action kubernetes.rollout_restart --resource deployment/payments
weirkey list --status pending_approval
weirkey approve $REQ --comment "ok"     # or: deny, cancel, show
weirkey gate "deploy web" --system $SYS --action kubernetes.rollout_restart \
  --resource deployment/web --timeout 1800   # for CI: wait, exit 0 only if approved
weirkey evidence --request $REQ && weirkey verify
weirkey systems add staging-cluster --kind kubernetes --environment staging   # admin
weirkey actors add lead --approver --external-id slack:U0123ABCD              # admin
weirkey actors update $ID --disable      # admin; also: --approver, --owner, --clear-owner, --external-id, --unlink, revoke-tokens
weirkey actors tokens $ID               # admin; expiry and last use; also: issue-token --expires-in-days 30
weirkey token rotate                     # replace your tokens with one only you know (renews expiry)
weirkey token list                       # your tokens' expiry and last use
```

## Shell completion

Enable shell completion for the `weirkey` CLI:

```bash
weirkey --install-completion
```

Restart your shell after installation to enable completion.

To display the completion script for manual installation
or customization, run:

```bash
weirkey --show-completion
```
