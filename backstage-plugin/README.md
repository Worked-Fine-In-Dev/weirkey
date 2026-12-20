<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# Weirkey for Backstage

Ask for infrastructure access in plain language and approve your teammates' requests, right in
Backstage. Everyone acts as themselves: Weirkey checks each person's Backstage sign-in, so
nobody pastes tokens, and nobody can approve their own request.

The plugin is for Backstage's new frontend system (`@backstage/frontend-plugin-api` 1.x).

## Install

```bash
yarn --cwd packages/app add backstage-plugin-weirkey
```

With feature discovery on, the app picks the plugin up by itself. Otherwise add it to your app:

```ts
import weirkeyPlugin from "backstage-plugin-weirkey";

export default createApp({ features: [weirkeyPlugin] });
```

The page is at `/weirkey`.

## Configure

**Proxy secret:** generate a secret that only Backstage's backend and Weirkey know:

```bash
openssl rand -hex 32
```

**Backstage:** add a proxy endpoint that forwards the signed-in user's Backstage token and adds
the secret in the `X-Weirkey-Proxy` header:

```yaml
# app-config.yaml
proxy:
  endpoints:
    /weirkey:
      target: https://weirkey.example.com
      credentials: forward
      headers:
        X-Weirkey-Proxy: ${WEIRKEY_PROXY_SECRET}
```

Set `WEIRKEY_PROXY_SECRET` in the Backstage backend's environment. Proxy settings stay in the
backend, so the browser never sees the secret.

**Weirkey:** set `WEIRKEY_BACKSTAGE_AUTH_URL` to your Backstage auth backend, for example
`https://backstage.example.com/api/auth`, and `WEIRKEY_BACKSTAGE_PROXY_SECRET` to the same
secret (32+ characters). The URL must equal the `iss` claim of Backstage user tokens, and Weirkey
fetches Backstage's signing keys from `<that URL>/.well-known/jwks.json`. Weirkey starts only
with both set.

Backstage gives the same user token to every proxy endpoint with `credentials: forward` and to
backend plugins, so Weirkey accepts a Backstage token only with the secret header. Keep the
secret out of other proxy endpoints and plugins, and don't use `credentials: forward` on proxy
endpoints you don't need it for: whoever receives a user's token could use it elsewhere until it
expires.

**People:** link each person's existing Weirkey actor to their Backstage user entity:

```bash
weirkey actors update <actor id> --external-id backstage:user:default/jane
```

Only human actors can sign in this way. Unlinked users, agents and disabled actors get a 401.
An actor has one `external_id`, so a person linked to Slack can't also be linked to Backstage yet.

## What it shows

- **Ask for access:** plain-language text, an optional system and a reason.
- **Waiting for your approval:** pending requests you may decide, with the proposed scope and the
  policy's reasons. Approve or deny.
- **Your requests:** status of everything you asked for, with Cancel and, once approved, Run it
  for changes Weirkey makes itself (restart, scale, Terraform).

Credentials are never shown in Backstage. For read access, use the CLI.
