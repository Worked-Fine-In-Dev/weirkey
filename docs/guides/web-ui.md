# Web UI

`weirkey-server` serves a small web UI at `/ui/`. People can ask for access, approve or deny
other people's requests, cancel or run their own, and read each request's scope, policy reasons
and evidence. Admins can also verify the evidence chain. Managing actors, systems and tokens
stays in the [CLI](cli.md).

Open `https://<your-weirkey>/ui/` and sign in in one of two ways:

- **With your identity provider**, when [OIDC sign-in](oidc.md) is configured on the server.
  Your account must be linked to a Weirkey actor, as for `weirkey login`.
- **With an API token**, for example one an admin created with `weirkey actors add`.

## Identity provider setup

The UI signs in with the same client as `weirkey login`, so the ID token's audience is
`WEIRKEY_OIDC_CLIENT_ID`. Allow that client the authorization code flow with PKCE and no
secret, and add `https://<your-weirkey>/ui/` as a redirect URI.

| Provider | Client setup |
|---|---|
| Okta | On the native app, add the Authorization Code grant and the redirect URI. Add your Weirkey address as a CORS trusted origin under Security → API |
| Entra ID | On the app registration, add a "Single-page application" platform with the redirect URI |
| Google | Not supported: Google's clients need a secret for this flow. Sign in with an API token instead |
| Auth0 | On the native application, add the redirect URI to Allowed Callback URLs and your Weirkey address to Allowed Origins (CORS) |
| Keycloak | On the client, turn on Standard flow, set PKCE to S256, and add the redirect URI and your Weirkey address as a web origin |

## How it's secured

- The UI is a few static files with no third-party code, served from the same origin as the
  API. Its Content-Security-Policy allows only its own scripts and styles, network calls only to
  Weirkey and your identity provider, and no framing. Weirkey reads the provider's configuration
  in the background when it starts; until that loads, the policy allows only the issuer's host,
  and a slow or unreachable provider never holds up the page or other API calls.
- Request text, comments and names are shown as plain text, never as HTML.
- Sign-in uses the authorization code flow with PKCE, `state` and `nonce`, and asks only for
  `openid`, plus `email` and `profile` when the provider supports them. The UI never gets a
  refresh token. When the ID token expires, you sign in again.
- The UI accepts a sign-in response only for the sign-in started in that tab, and ignores any
  other. For a provider error it shows its own message for the error code, never text from
  the link.
- The UI signs in only over `https://`, or `http://localhost` for development.
- The ID token or API token is kept in the browser tab's `sessionStorage`, so closing the tab
  signs you out. It's sent only to Weirkey, as a bearer token, never in cookies.
- The server checks every call exactly as it does for the CLI. The UI hides buttons you can't
  use, but the server enforces the rules: nobody can approve their own request.

Set `WEIRKEY_UI_ENABLED=false` to turn the UI off. `/ui/` then returns 404.

## Development

The UI's TypeScript lives in `web/`. `npm run build` compiles it into
`server/src/weirkey_server/static/`, next to `index.html` and `style.css`, and CI checks that
the compiled files match the source.

```bash
cd web
npm ci
npm run typecheck
npm test
npm run build
```
