<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# Weirkey for Backstage

Ask for infrastructure access in plain language and approve your teammates' requests, right in
Backstage. Everyone acts as themselves: Weirkey checks each person's Backstage sign-in, so
nobody pastes tokens, and nobody can approve their own request.

The plugin is for Backstage's new frontend system (`@backstage/frontend-plugin-api` 1.x).

## Install

The plugin has two parts: this frontend plugin, and
[`backstage-plugin-weirkey-backend`](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin-backend/README.md), which calls Weirkey
for the signed-in user. Install both:

```bash
yarn --cwd packages/app add backstage-plugin-weirkey
yarn --cwd packages/backend add backstage-plugin-weirkey-backend
```

With feature discovery on, the app picks the frontend plugin up by itself. Otherwise add it to
your app:

```ts
import weirkeyPlugin from "backstage-plugin-weirkey";

export default createApp({ features: [weirkeyPlugin] });
```

Add the backend plugin to your backend:

```ts
// packages/backend/src/index.ts
backend.add(import("backstage-plugin-weirkey-backend"));
```

The page is at `/weirkey`.

## Configure

**Signing key:** generate an Ed25519 key pair. Backstage's backend keeps the private key, and
Weirkey gets the public key:

```bash
openssl genpkey -algorithm ed25519 -out weirkey-backstage.pem
openssl pkey -in weirkey-backstage.pem -pubout
```

**Backstage:** point the backend plugin at Weirkey and give it the private key:

```yaml
# app-config.yaml
weirkey:
  baseUrl: https://weirkey.example.com
  privateKey: ${WEIRKEY_BACKSTAGE_PRIVATE_KEY}
```

Set `WEIRKEY_BACKSTAGE_PRIVATE_KEY` in the Backstage backend's environment to the contents of
`weirkey-backstage.pem`. The key stays in the backend; the browser never sees it. Remove any
`/weirkey` proxy endpoint from an earlier setup.

**Weirkey:** set `WEIRKEY_BACKSTAGE_PUBLIC_KEY` to the public key (the PEM that
`openssl pkey -pubout` printed). `baseUrl` must be Weirkey's root URL: if a reverse proxy serves
Weirkey under a path, start Weirkey with that path as its root path.

The backend plugin checks the user's Backstage sign-in, then calls Weirkey with an assertion it
signs: it names the user, Weirkey, and the one method and path it is for, and expires after 60
seconds. Weirkey never accepts a Backstage user token itself, because Backstage gives the same
token to every proxy endpoint with `credentials: forward` and to every backend plugin. The
backend plugin passes on only the calls this page makes, so it can't be used to mint tokens or
change actors. Anyone who has the private key can act as any linked Backstage user, so keep it
only in the Backstage backend and rotate it if it leaks: set a new key pair on both sides.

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
