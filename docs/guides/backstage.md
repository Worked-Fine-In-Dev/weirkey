# Backstage

The [Backstage plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin/README.md) lets people ask for access from Backstage,
each as themselves, and see what waits for their approval. It has a frontend plugin and a [backend plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin-backend/README.md).
Generate an Ed25519 key pair (`openssl genpkey -algorithm ed25519`), give the private key to
the backend plugin as `weirkey.privateKey`, and set `WEIRKEY_BACKSTAGE_PUBLIC_KEY` to the public
key (`openssl pkey -pubout`). Then link each person:
`weirkey actors update <id> --external-id backstage:user:default/jane`. Setup is in the plugin's
README.

The backend plugin checks each user's Backstage sign-in and calls Weirkey with an assertion it
signs for that user and that one call (method and path), valid for 60 seconds. Only linked,
enabled human actors can sign in this way.

Weirkey never accepts Backstage's own user tokens, but Backstage forwards the same token to every
proxy endpoint with `credentials: forward` and to backend plugins, and any of them can send it to
the backend plugin, which then signs for the user while the token is valid. So a Backstage
sign-in can only view and ask: the backend plugin passes on reading the user's requests and
systems and asking for access, and Weirkey returns 403 when a Backstage sign-in approves,
denies, re-scopes, runs, cancels or collects a request. Approvers decide in the
[web UI](web-ui.md) or [Slack](slack.md), and requesters run or cancel in the web UI or with the
[CLI](cli.md).

**Upgrading.** Earlier versions verified forwarded Backstage tokens with
`WEIRKEY_BACKSTAGE_AUTH_URL`. Weirkey now refuses to start with that set: install the backend
plugin, set `WEIRKEY_BACKSTAGE_PUBLIC_KEY`, and remove the `/weirkey` proxy endpoint.
