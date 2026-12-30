# Signing in with your identity provider (OIDC)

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
| Auth0 | `https://<tenant>.<region>.auth0.com/`, with the trailing slash | Native application with the Device Code grant on, and "OIDC Conformant" on under Advanced Settings |
| PingOne | `https://auth.pingone.com/<environment-id>/as` | Native application with the Device Authorization grant and no client secret |
| Keycloak | `https://<keycloak>/realms/<realm>` | Public OpenID Connect client with "OAuth 2.0 Device Authorization Grant" on; [try it](#try-it-with-keycloak) |
| Amazon Cognito | `https://cognito-idp.<region>.amazonaws.com/<user-pool-id>` | Not for `weirkey login`: Cognito has no device sign-in. Use API tokens, or federate your IdP (or IAM Identity Center through SAML) into one of the providers above |

`weirkey login` uses the OAuth device authorization grant (RFC 8628), so a provider must offer
it; a provider whose discovery document has no `device_authorization_endpoint` can't be used
with the CLI.

How it's secured:
- Weirkey verifies every ID token against the signing keys your provider publishes. It checks
  the issuer, the audience (your client ID), expiry and issue time, and accepts only asymmetric
  signatures, never `none` or shared-secret ones. It reads the keys before touching the database.
- Only linked, enabled human actors can sign in through human OIDC (`WEIRKEY_OIDC_ISSUER`). AI
  agents and CI workloads authenticate with API tokens or [federated workload OIDC JWTs](#workload-oidc-for-ai-agents-and-ci)
  (`WEIRKEY_WORKLOAD_OIDC_ISSUERS`), and the same approval and Segregation of Duties rules apply.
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

## Workload OIDC for AI agents and CI

AI agents, coding bots, and CI/CD runners can authenticate with short-lived federated OIDC JWTs
instead of static API tokens (for example GitHub Actions OIDC, Kubernetes projected service-account
tokens, SPIFFE/SPIRE, AWS/GCP/Azure workload identity, or vendor SaaS AI issuers).

1. Configure one or more trusted issuers via `WEIRKEY_WORKLOAD_OIDC_ISSUERS` (a JSON array of
   `{"name", "issuer", "audience"}` objects with `https://` issuer/JWKS URLs):

```bash
export WEIRKEY_WORKLOAD_OIDC_ISSUERS='[
  {"name": "github", "issuer": "https://token.actions.githubusercontent.com", "audience": "https://weirkey.example.com"}
]'
```

2. Link an `agent` actor (human-owned or org-owned) to `workload:<name>:<sub>`:

```bash
weirkey actors add deploy-bot --kind agent \
  --external-id "workload:github:repo:acme/infra:ref:refs/heads/main"
```

Weirkey verifies asymmetric JWT signatures (`RS*`, `ES*`, `PS*`, `EdDSA`), `iss`, `aud`, `exp`,
`sub`, and `azp` (for multi-audience tokens), accepts only enabled `agent` actors, and still blocks
agents whose human owner is disabled. See [Configuration reference](../reference/configuration.md).

## Try it with Keycloak

To try sign-in before your provider is set up, run the trial Keycloak realm in
`deploy/keycloak` with the Compose stack. It has one public client, `weirkey`, and two users,
`ops` and `sec`, with fixed IDs and passwords, so it is for trials only:

```bash
deploy/keycloak/trial-certs.sh deploy/keycloak/trial   # a CA and a localhost certificate
docker compose -f docker-compose.yml -f docker-compose.keycloak.yml up --build
```

Link admins to `oidc:7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d01` (`ops`) and
`oidc:7d3f1c2a-5b8e-4a6d-9c0f-1e2a3b4c5d02` (`sec`), then sign in with
`SSL_CERT_FILE=deploy/keycloak/trial/ca-bundle.pem weirkey login`. Keycloak takes a few seconds to
start, so Weirkey may answer sign-ins with 503 for up to 30 seconds after `up`. For production, run Keycloak with your own realm, users and a
certificate your servers already trust, and set `WEIRKEY_OIDC_ISSUER` to that realm.
