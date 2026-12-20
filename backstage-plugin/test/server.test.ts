// Signs in to a real Weirkey with Backstage user tokens. Needs a server started with
// WEIRKEY_BACKSTAGE_AUTH_URL=http://127.0.0.1:7007/api/auth and WEIRKEY_BACKSTAGE_PROXY_SECRET set to
// WEIRKEY_TEST_PROXY_SECRET; skipped without WEIRKEY_TEST_URL.
import assert from "node:assert/strict";
import { generateKeyPairSync, randomUUID, sign } from "node:crypto";
import { createServer } from "node:http";
import { after, before, test } from "node:test";
import { WeirkeyClient, type WeirkeyError } from "../src/api.ts";

const url = process.env.WEIRKEY_TEST_URL;
const adminToken = process.env.WEIRKEY_TEST_TOKEN ?? "";
const proxySecret = process.env.WEIRKEY_TEST_PROXY_SECRET ?? "";
const issuer = "http://127.0.0.1:7007/api/auth";
const { privateKey, publicKey } = generateKeyPairSync("ec", { namedCurve: "P-256" });
const kid = randomUUID();
const jwks = createServer((req, res) => {
  if (req.url !== "/api/auth/.well-known/jwks.json") return void res.writeHead(404).end();
  const key = { ...publicKey.export({ format: "jwk" }), kid, alg: "ES256", use: "sig" };
  res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({ keys: [key] }));
});

const b64 = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");

function backstageToken(sub: string): string {
  const now = Math.floor(Date.now() / 1000);
  const head = b64({ alg: "ES256", kid, typ: "vnd.backstage.user" });
  const body = b64({ iss: issuer, sub, ent: [sub], aud: "backstage", iat: now, exp: now + 600 });
  const sig = sign("sha256", Buffer.from(`${head}.${body}`), { key: privateKey, dsaEncoding: "ieee-p1363" });
  return `${head}.${body}.${sig.toString("base64url")}`;
}

/** The plugin's client with the user's token and proxy secret added, as Backstage's proxy does. */
function signedInAs(sub: string, secret = proxySecret): WeirkeyClient {
  const token = backstageToken(sub);
  return new WeirkeyClient({
    discoveryApi: { getBaseUrl: async () => url ?? "" },
    proxyPath: "",
    fetchApi: {
      fetch: (input, init) =>
        fetch(input, {
          ...init,
          headers: {
            ...(init?.headers as Record<string, string>),
            Authorization: `Bearer ${token}`,
            "X-Weirkey-Proxy": secret,
          },
        }),
    },
  });
}

async function admin(method: string, path: string, body?: unknown, token = adminToken): Promise<any> {
  const resp = await fetch(`${url}${path}`, {
    method,
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  assert.ok(resp.ok, `${method} ${path}: ${resp.status} ${await resp.clone().text()}`);
  return resp.json();
}

before(() => new Promise<void>((resolve) => jwks.listen(7007, "127.0.0.1", resolve)));
after(() => new Promise<void>((resolve) => jwks.close(() => resolve())));

test("Backstage users ask and approve as themselves", { skip: !url }, async () => {
  const run = randomUUID().slice(0, 8);
  const devRef = `user:default/dev-${run}`;
  const leeRef = `user:default/lee-${run}`;
  await admin("POST", "/v1/actors", {
    kind: "human",
    name: `dev-${run}`,
    external_id: `backstage:${devRef}`,
    is_approver: true,
  });
  // Whoever links a sign-in could use it, so a second admin links the approver's.
  const ops = await admin("POST", "/v1/actors", { kind: "human", name: `ops-${run}`, is_admin: true });
  await admin(
    "POST",
    "/v1/actors",
    { kind: "human", name: `lee-${run}`, external_id: `backstage:${leeRef}`, is_approver: true },
    ops.token,
  );
  const system = await admin("POST", "/v1/systems", {
    name: `prod-${run}`,
    kind: "kubernetes",
    environment: "production",
  });

  const dev = signedInAs(devRef);
  assert.equal((await dev.me()).name, `dev-${run}`);
  const req = await dev.request({
    text: "restart the payments deployment for 30 minutes",
    systemId: system.id,
  });
  assert.equal(req.status, "pending_approval");

  await assert.rejects(dev.decide(req.id, "approve"), (err: WeirkeyError) => err.status === 403);
  // A token replayed without the proxy secret, as another proxy target could, is refused.
  await assert.rejects(signedInAs(leeRef, "").decide(req.id, "approve"), (err: WeirkeyError) => err.status === 401);
  const approved = await signedInAs(leeRef).decide(req.id, "approve");
  assert.equal(approved.status, "approved");

  await assert.rejects(signedInAs(`user:default/nobody-${run}`).me(), (err: WeirkeyError) => err.status === 401);
});
