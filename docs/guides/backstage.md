# Backstage

The [Backstage plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin/README.md) lets people ask and approve from Backstage,
each as themselves. Set `WEIRKEY_BACKSTAGE_AUTH_URL` to your Backstage auth backend (for example
`https://backstage.example.com/api/auth`), proxy `/weirkey` to Weirkey with
`credentials: forward`, and link each person:
`weirkey actors update <id> --external-id backstage:user:default/jane`. Weirkey verifies every
Backstage user token against Backstage's published signing keys, and only linked, enabled human
actors can sign in this way. The same approval rules apply as for API tokens.
