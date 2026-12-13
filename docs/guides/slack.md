# Slack approvals

Weirkey posts a card with Approve and Deny buttons to a channel whenever a request needs a
human, and the `/weirkey` slash command lets people ask in plain language from Slack.

1. Create a Slack app with the `chat:write` bot scope and invite it to the approvals channel.
2. Point **Interactivity** at `https://<weirkey>/v1/slack/interactions` and a `/weirkey` slash
   command at `https://<weirkey>/v1/slack/commands`.
3. Set `WEIRKEY_SLACK_SIGNING_SECRET`, `WEIRKEY_SLACK_BOT_TOKEN` and
   `WEIRKEY_SLACK_APPROVAL_CHANNEL` (channel ID).
4. Link each person to their existing actor, never a second one:
   `weirkey actors update <id> --external-id slack:<Slack user ID>`.

Every callback must carry a valid Slack signature less than five minutes old. Button clicks go
through the same checks as the API: unknown Slack users, non-approvers and agents can't approve,
and requesters can't approve their own requests. Approvals record `"via": "slack"` in the evidence
log. Request text in cards is escaped, so it can't mention `@channel` or hide links. If a scope is
too long to show in full, the card offers only Deny; review and approve it from the CLI. If Slack is down, the
request still goes through and approvers can use the CLI or API. A card isn't updated when
someone decides through the CLI or API instead; clicking it afterwards says the request is no
longer pending.
