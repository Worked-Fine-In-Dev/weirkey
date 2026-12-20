# Backstage

The [Backstage plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin/README.md) lets people ask and approve from Backstage,
each as themselves. It has a frontend plugin and a [backend plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin-backend/README.md).
Generate an Ed25519 key pair (`openssl genpkey -algorithm ed25519`), give the private key to
the backend plugin as `weirkey.privateKey`, and set `WEIRKEY_BACKSTAGE_PUBLIC_KEY` to the public
key (`openssl pkey -pubout`). Then link each person:
`weirkey actors update <id> --external-id backstage:user:default/jane`. Setup is in the plugin's
README.

The backend plugin checks each user's Backstage sign-in and calls Weirkey with an assertion it
signs for that user and that one call (method and path), valid for 60 seconds. Weirkey never
accepts Backstage's own user tokens: Backstage forwards the same token to every proxy endpoint
with `credentials: forward` and to backend plugins, so any of them could replay it. Only linked,
enabled human actors can sign in this way, and the backend plugin passes on only the calls the
Backstage page makes. The same approval rules apply as for API tokens.

**Upgrading.** Earlier versions verified forwarded Backstage tokens with
`WEIRKEY_BACKSTAGE_AUTH_URL`. Weirkey now refuses to start with that set: install the backend
plugin, set `WEIRKEY_BACKSTAGE_PUBLIC_KEY`, and remove the `/weirkey` proxy endpoint.
