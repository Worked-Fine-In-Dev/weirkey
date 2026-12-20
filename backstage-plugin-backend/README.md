<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# Weirkey for Backstage: backend plugin

The backend half of the [Weirkey Backstage plugin](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/backstage-plugin/README.md). It serves
`/api/weirkey` and calls Weirkey for the signed-in user, so Weirkey never receives the user's
Backstage token.

For each call it:

1. checks the caller's Backstage credentials and refuses anything but a signed-in user, such as
   another plugin's service token or a cookie;
2. passes on only the calls the frontend plugin makes: who am I, systems, requests, and
   asking, approving, cancelling and running a request;
3. sends Weirkey an assertion signed with its own Ed25519 key, naming the user's entity ref,
   the audience `weirkey`, and the method and path of this call, valid for 60 seconds.

Weirkey checks the assertion against `WEIRKEY_BACKSTAGE_PUBLIC_KEY` and acts as the human actor
linked to `backstage:<user entity ref>`. An assertion is no use for a different call, and a
Backstage token forwarded to some other service is no use to Weirkey at all.

## Install

```bash
yarn --cwd packages/backend add backstage-plugin-weirkey-backend
```

```ts
// packages/backend/src/index.ts
backend.add(import("backstage-plugin-weirkey-backend"));
```

## Configure

```bash
openssl genpkey -algorithm ed25519 -out weirkey-backstage.pem
openssl pkey -in weirkey-backstage.pem -pubout   # goes in WEIRKEY_BACKSTAGE_PUBLIC_KEY
```

```yaml
# app-config.yaml
weirkey:
  baseUrl: https://weirkey.example.com # Weirkey's root URL
  privateKey: ${WEIRKEY_BACKSTAGE_PRIVATE_KEY} # the PEM above
```

`privateKey` is marked secret in the config schema, so Backstage never sends it to the browser.
Whoever has it can act as any linked Backstage user: keep it in the Backstage backend only, and
replace the key pair on both sides if it leaks. Code running inside the Backstage backend can
read its config, so install only backend plugins you trust.
