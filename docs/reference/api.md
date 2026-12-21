# API

| Method & path                         | Who            | Purpose                              |
|---------------------------------------|----------------|--------------------------------------|
| `GET /healthz`                        | anyone         | Liveness                             |
| `POST /v1/actors`                     | admin          | Create a human or agent; returns token |
| `GET /v1/actors`, `GET /v1/actors/me` | admin / any    | List actors / who am I               |
| `PATCH /v1/actors/{id}`               | admin          | Set `external_id`, `is_approver`, or `disabled` (revokes its and its agents' tokens) |
| `PATCH /v1/actors/{id}` relink/unlink | admin          | Also revokes tokens minted through the old sign-in |
| `GET /v1/actors/{id}/tokens`          | admin          | List an actor's tokens: expiry, last use |
| `POST /v1/actors/{id}/tokens`         | admin          | Issue another API token (`expires_in_days` optional) |
| `DELETE /v1/actors/{id}/tokens`       | admin          | Revoke all of an actor's tokens      |
| `GET /v1/actors/me/tokens`            | any            | List your tokens: expiry, last use   |
| `POST /v1/actors/me/tokens`           | any            | Replace your tokens (e.g. after a leak or before expiry) |
| `POST /v1/systems`, `GET /v1/systems` | admin / any    | Register / list target systems       |
| `GET /v1/connectors`                  | admin          | List the [enabled connectors](../deploy/connectors.md) |
| `POST /v1/requests`                   | any            | Submit text and/or a scoped request  |
| `GET /v1/requests[/{id}]`             | any*           | List / fetch requests                |
| `POST /v1/requests/{id}/scope`        | requester      | Set scope on a text-only request     |
| `POST /v1/requests/{id}/approvals`    | approver/admin | Approve or deny                      |
| `POST /v1/requests/{id}/execute`      | requester      | Weirkey makes the change (restart, scale) |
| `POST /v1/requests/{id}/credentials`  | requester      | Issue short-lived credentials (once) |
| `POST /v1/requests/{id}/cancel`       | requester/admin| Cancel; revokes live credentials     |
| `GET /v1/evidence`                    | admin, or any with `request_id` | Read the evidence log |
| `GET /v1/evidence/verify`             | admin          | Verify the hash chain                |
| `POST /v1/slack/interactions`, `POST /v1/slack/commands` | Slack (signed) | Approval buttons, `/weirkey` |

\* Agents only see requests they made.

The full spec is committed at `server/openapi.json`; CI fails if it drifts from the code
(regenerate with `uv run python -m weirkey_server.openapi > server/openapi.json`).


## Walkthrough with curl


```bash
API=http://localhost:8000
JSON="Content-Type: application/json"
ADMIN="Authorization: Bearer $WEIRKEY_BOOTSTRAP_ADMIN_TOKEN"

# Register a target system and the first two admins, linked to their OIDC sign-ins
SYS=$(curl -s -H "$JSON" -H "$ADMIN" -X POST $API/v1/systems \
  -d '{"name":"prod-cluster","kind":"kubernetes","environment":"production"}' | jq -r .id)
for who in ops sec; do
  curl -s -H "$JSON" -H "$ADMIN" -X POST $API/v1/actors \
    -d "{\"kind\":\"human\",\"name\":\"$who\",\"is_admin\":true,\"external_id\":\"oidc:$who\"}" >/dev/null
done

# Unset WEIRKEY_BOOTSTRAP_ADMIN_TOKEN and restart the server: while it is set, the bootstrap
# admin counts as having set up everything, so nothing can be approved. Restarting revokes every
# token it minted, so the admins sign in: send their ID tokens (weirkey login, or your provider).
OPS="Authorization: Bearer $OPS_ID_TOKEN"
ADMIN=$OPS

# Two people; a second admin sets up the approver, since whoever issues a token could use it
DEV=$(curl -s -H "$JSON" -H "$OPS" -X POST $API/v1/actors -d '{"kind":"human","name":"dev"}' | jq -r .token)
LEAD=$(curl -s -H "$JSON" -H "Authorization: Bearer $SEC_ID_TOKEN" -X POST $API/v1/actors -d '{"kind":"human","name":"lead","is_approver":true}' | jq -r .token)

# Dev asks for a scoped action; production needs a human, so it waits in pending_approval
REQ=$(curl -s -H "$JSON" -H "Authorization: Bearer $DEV" -X POST $API/v1/requests -d "{
  \"text\": \"Restart the payments pods in production for 30 minutes\",
  \"system_id\": \"$SYS\",
  \"scope\": {\"action\": \"kubernetes.rollout_restart\", \"resources\": [\"deployment/payments\"],
            \"duration_seconds\": 1800, \"params\": {\"namespace\": \"payments\"}}
}" | jq -r .id)

# Lead approves (dev cannot approve their own request); evidence shows every step
curl -s -H "$JSON" -H "Authorization: Bearer $LEAD" -X POST $API/v1/requests/$REQ/approvals -d '{"verdict":"approve"}'
curl -s -H "$ADMIN" "$API/v1/evidence?request_id=$REQ" | jq '.[].event_type'
curl -s -H "$ADMIN" $API/v1/evidence/verify
```
