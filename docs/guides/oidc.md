# Signing in with Okta, Entra ID or Google (OIDC)

People can sign in with your identity provider instead of using an API token:

```bash
weirkey login     # prints a URL and a code; sign in from any browser
weirkey whoami
weirkey logout
```

Set `WEIRKEY_OIDC_ISSUER` and `WEIRKEY_OIDC_CLIENT_ID` on the server, then link each person to
the value of their `sub` claim: `weirkey actors update <id> --external-id oidc:00u1abcd`. If
nobody is linked yet, `weirkey login` prints the command to run.

OIDC is the recommended sign-in. Until your provider is ready, admins can instead sign in with
tokens they make and enroll by hash, if you turn that on:
[Signing in without OIDC](../security.md#signing-in-without-oidc).

| Provider | Issuer | Client setup |
|---|---|---|
| Okta | `https://<org>.okta.com/oauth2/default` | Native app with the Device Authorization and Refresh Token grants |
| Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` | App registration with "Allow public client flows" on |
| Google | `https://accounts.google.com` | OAuth client of type "TVs and Limited Input devices"; pass its secret with `weirkey login --client-secret` (Google treats it as public) |

How it's secured:
- Weirkey verifies every ID token against the signing keys your provider publishes. It checks
  the issuer, the audience (your client ID), expiry and issue time, and accepts only asymmetric
  signatures, never `none` or shared-secret ones. It reads the keys before touching the database.
- Only linked, enabled human actors can sign in this way. Agents always use API tokens, and the
  same approval rules apply, so nobody can approve their own request.
- An ID token can't create or rotate API tokens.
- `weirkey login` saves the token, readable only by you, in `~/.weirkey/login.json`, and sends
  it only to the Weirkey server you signed in to, over https (plain http only to localhost). It
  refreshes the token when it expires. `WEIRKEY_TOKEN` takes precedence when set.
- Only the CLI and the [web UI](web-ui.md) use this sign-in. The Python SDK, the MCP server and
  agent integrations need an explicit `WEIRKEY_TOKEN`, so an agent started by a signed-in person
  never acts as them.
- To link people by email instead, set `WEIRKEY_OIDC_USER_CLAIM=email`. Weirkey then accepts
  only tokens whose `email_verified` is true, which rules out Entra ID. Prefer `sub`: some
  providers let users change their email. On Entra ID, `WEIRKEY_OIDC_USER_CLAIM=oid` links
  people by their object ID. Weirkey refuses to start with any other claim, such as
  `preferred_username`, because users can often change it and sign in as a colleague.
- The issuer and its signing-key URL must be `https://`.
- Weirkey reads the provider's configuration when it starts, retrying every 30 seconds until it
  loads. Until then it answers ID tokens with 503 and `Retry-After` instead of waiting on the
  provider, and API tokens keep working.
