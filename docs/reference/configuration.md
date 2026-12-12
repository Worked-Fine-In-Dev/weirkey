# Configuration

| Variable                          | Default                  |
|-----------------------------------|--------------------------|
| `WEIRKEY_DATABASE_URL`            | `sqlite:///./weirkey.db` |
| `WEIRKEY_BOOTSTRAP_ADMIN_TOKEN`   | unset (no admin created; unsetting it later revokes it) |
| `WEIRKEY_EVIDENCE_KEY`            | unset (unkeyed SHA-256; set it in production) |
| `WEIRKEY_BOOTSTRAP_ADMIN_NAME`    | `admin`                  |
| `WEIRKEY_MAX_REQUEST_TTL_SECONDS` | `28800`                  |
| `WEIRKEY_OPA_URL`                 | unset (approval for all) |
| `WEIRKEY_OPA_DECISION_PATH`       | `weirkey/decision`       |
| `WEIRKEY_OPA_TIMEOUT_SECONDS`     | `5.0`                    |
| `WEIRKEY_LLM_URL`                 | unset (built-in rules)   |
| `WEIRKEY_LLM_MODEL`               | `gpt-4o-mini`            |
| `WEIRKEY_LLM_API_KEY`             | unset                    |
| `WEIRKEY_LLM_TIMEOUT_SECONDS`     | `20.0`                   |
| `WEIRKEY_SLACK_SIGNING_SECRET`    | unset (Slack routes off) |
| `WEIRKEY_SLACK_BOT_TOKEN`         | unset (no cards posted)  |
| `WEIRKEY_SLACK_APPROVAL_CHANNEL`  | unset (no cards posted)  |
| `WEIRKEY_SLACK_API_URL`           | `https://slack.com/api`  |
| `WEIRKEY_KUBECONFIG`              | unset (`~/.kube/config`) |
| `WEIRKEY_SWEEP_INTERVAL_SECONDS`  | `30` (`0` turns it off)  |

Both secrets must be at least 32 characters. Keep `WEIRKEY_EVIDENCE_KEY` stable: changing it
makes existing events fail verification.

**Identities.** Give each person one human actor; to link Slack later, set `external_id` on
that actor instead of creating another. A token never approves a request whose requester
issued it, even after rotation: whoever minted a token could also have rotated it. So an
admin's own request needs an approver whose token another admin issued, or a Slack approval.
