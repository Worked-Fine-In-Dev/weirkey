# TypeScript SDK

`npm install weirkey` gives the same client to TypeScript and JavaScript, with no dependencies
(Node.js 22+, Deno, Bun). See [sdk-typescript](https://github.com/Worked-Fine-In-Dev/weirkey/blob/main/sdk-typescript/README.md).

```ts
import { Client } from "weirkey";

const wk = new Client(); // WEIRKEY_API_URL (https://, or http:// to localhost) and WEIRKEY_TOKEN
const req = await wk.request("restart the payments pods in staging", { wait: true });
if (req.status === "approved") await wk.execute(req.id);
```
