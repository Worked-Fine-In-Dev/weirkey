<img src="https://raw.githubusercontent.com/Worked-Fine-In-Dev/weirkey/main/docs/assets/logo.png" alt="Weirkey logo" width="96" height="96">

# weirkey (TypeScript)

TypeScript client for [Weirkey](https://github.com/Worked-Fine-In-Dev/weirkey): ask for
infrastructure access in plain language; policy-checked, human-approved, short-lived. It has
no dependencies and runs on Node.js 22+, Deno and Bun. The Weirkey API sends no CORS headers,
so in a browser it works only from a page served on the same origin as the API.

```ts
import { Client, WeirkeyError, scope } from "weirkey";

const wk = new Client(); // reads WEIRKEY_API_URL and WEIRKEY_TOKEN
const req = await wk.request("restart the payments pods in staging", {
  wait: true,
  timeoutMs: 600_000,
});
if (req.status === "approved") {
  await wk.execute(req.id); // Weirkey restarts it; for log access use wk.credentials(req.id)
}
// or give the scope yourself:
await wk.request({
  system: systemId,
  scope: scope("kubernetes.scale", ["deployment/web"], 3600, { replicas: 3 }),
});
```

`wait: true` polls until the request leaves `pending_approval`; it returns `approved`,
`denied`, `cancelled` or `expired`, or throws `WaitTimeoutError`. Pass `signal` to stop
waiting. A request the AI couldn't scope stays `submitted`. API errors throw `WeirkeyError`
with the HTTP `status` and the API's `detail`.

The client covers the same API as the Python SDK: `request`, `wait`, `get`, `listRequests`,
`setScope`, `approve`, `deny`, `cancel`, `execute`, `credentials`, `evidence`, `verify`,
`whoami`, `actors`, `addActor`, `updateActor`, `issueToken`, `tokens`, `revokeTokens`, `rotateToken`,
`systems` and `addSystem`. Types for every request and response are generated from the
server's OpenAPI spec and exported (`Request`, `Scope`, `Actor`, ..., and `paths`).

## Development

```bash
npm ci
npm run typecheck
npm test            # set WEIRKEY_TEST_URL and WEIRKEY_TEST_TOKEN to also test a live server
npm run generate    # after changing server/openapi.json
npm run build
```
