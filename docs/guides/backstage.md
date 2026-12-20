# Backstage

The [Backstage plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin/README.md) lets people ask and approve from Backstage,
each as themselves. Set `WEIRKEY_BACKSTAGE_AUTH_URL` to your Backstage auth backend (for example
`https://backstage.example.com/api/auth`) and `WEIRKEY_BACKSTAGE_PROXY_SECRET` to a random
secret (`openssl rand -hex 32`). Proxy `/weirkey` to Weirkey with `credentials: forward` and the
same secret in the `X-Weirkey-Proxy` header, then link each person:
`weirkey actors update <id> --external-id backstage:user:default/jane`. Setup is in the plugin's
README.

Weirkey verifies every Backstage user token against Backstage's published signing keys, and only
linked, enabled human actors can sign in this way. Backstage forwards the same token to every
proxy endpoint with `credentials: forward` and to backend plugins, so Weirkey ignores Backstage
tokens that arrive without the proxy secret. Keep the secret in the `/weirkey` proxy endpoint
only. The same approval rules apply as for API tokens.
