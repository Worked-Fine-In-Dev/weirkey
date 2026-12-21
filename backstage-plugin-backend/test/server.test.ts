// The frontend plugin's client, through this backend plugin, against a real Weirkey. Needs a server
// started with WEIRKEY_BACKSTAGE_PUBLIC_KEY set to the public half of the Ed25519 key in
// WEIRKEY_TEST_PRIVATE_KEY_FILE; skipped without WEIRKEY_TEST_URL.
import assert from "node:assert/strict";
import { generateKeyPairSync, randomUUID, sign } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { after, before, test } from "node:test";
import { WeirkeyClient, type WeirkeyError } from "../../backstage-plugin/src/api.ts";
import { createWeirkeyHandler } from "../src/handler.ts";

const url = process.env.WEIRKEY_TEST_URL;
const adminToken = process.env.WEIRKEY_TEST_TOKEN ?? "";
// A second admin the bootstrap admin created, as scripts/e2e-server.sh sets up.
const opsToken = process.env.WEIRKEY_TEST_OPS_TOKEN ?? "";
const keyFile = process.env.WEIRKEY_TEST_PRIVATE_KEY_FILE;

// Stands in for Backstage: the "user token" is the entity ref, which httpAuth would verify.
const sent: { url: string; init: RequestInit }[] = [];
let backend: Server | undefined;
let backendUrl = "";

before(async () => {
  if (!url || !keyFile) return;
  const handler = createWeirkeyHandler({
    httpAuth: {
      credentials: async (req) => {
        const userEntityRef = String(req.headers.authorization).replace(/^Bearer /, "");
        return { $$type: "@backstage/BackstageCredentials", principal: { type: "user", userEntityRef } } as any;
      },
    },
    baseUrl: url,
    privateKey: readFileSync(keyFile, "utf8"),
    fetch: (input, init) => {
      sent.push({ url: String(input), init: init ?? {} });
      return fetch(input, init);
    },
  });
  backend = createServer((req, res) =>
    handler(req as any, res as any, (err?: unknown) => {
      res.writeHead(err ? 500 : 404).end(String(err ?? "not found"));
    }),
  );
  await new Promise<void>((resolve) => backend!.listen(0, "127.0.0.1", resolve));
  backendUrl = `http://127.0.0.1:${(backend.address() as AddressInfo).port}`;
});
after(() => new Promise<void>((resolve) => (backend ? backend.close(() => resolve()) : resolve())));

/** The frontend plugin's client, as Backstage's fetchApi sends it: with the user's token. */
function signedInAs(ref: string): WeirkeyClient {
  return new WeirkeyClient({
    discoveryApi: { getBaseUrl: async () => backendUrl },
    fetchApi: {
      fetch: (input, init) =>
        fetch(input, {
          ...init,
          headers: { ...(init?.headers as Record<string, string>), Authorization: `Bearer ${ref}` },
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

/** A user token as Backstage issues it and forwards it to every `credentials: forward` target. */
function backstageToken(sub: string): string {
  const { privateKey } = generateKeyPairSync("ec", { namedCurve: "P-256" });
  const b64 = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const now = Math.floor(Date.now() / 1000);
  const head = b64({ alg: "ES256", kid: "k1", typ: "vnd.backstage.user" });
  const body = b64({ iss: "http://127.0.0.1:7007/api/auth", sub, aud: "backstage", iat: now, exp: now + 600 });
  const sig = sign("sha256", Buffer.from(`${head}.${body}`), { key: privateKey, dsaEncoding: "ieee-p1363" });
  return `${head}.${body}.${sig.toString("base64url")}`;
}

async function status(path: string, token: string, method = "POST"): Promise<number> {
  const resp = await fetch(`${url}${path}`, {
    method,
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
    body: method === "POST" ? JSON.stringify({ verdict: "approve" }) : undefined,
  });
  return resp.status;
}

test("Backstage users ask as themselves; approvals happen outside Backstage", { skip: !url || !keyFile }, async () => {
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
  const lee = await admin(
    "POST",
    "/v1/actors",
    { kind: "human", name: `lee-${run}`, external_id: `backstage:${leeRef}`, is_approver: true },
    opsToken,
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

  // Neither Lee's Backstage token, as another proxy target receives it, nor an assertion the
  // plugin signed for Lee's other calls, can approve, and the plugin doesn't pass approvals on.
  const approve = `/v1/requests/${req.id}/approvals`;
  assert.equal(await status(approve, backstageToken(leeRef)), 401);
  const leeInBackstage = signedInAs(leeRef);
  assert.equal((await leeInBackstage.me()).name, `lee-${run}`);
  const meAssertion = (sent.at(-1)?.init.headers as Record<string, string>).Authorization!.slice(7);
  assert.equal(await status("/v1/actors/me", meAssertion, "GET"), 200);
  assert.equal(await status(approve, meAssertion), 401);
  const sentBefore = sent.length;
  const viaPlugin = await fetch(`${backendUrl}${approve}`, {
    method: "POST",
    headers: { Authorization: `Bearer ${leeRef}`, "Content-Type": "application/json" },
    body: JSON.stringify({ verdict: "approve" }),
  });
  assert.equal(viaPlugin.status, 404);
  assert.equal(sent.length, sentBefore);

  // Lee approves with their own Weirkey credentials, as in the web UI.
  assert.equal(await status(approve, lee.token), 200);

  await assert.rejects(signedInAs(`user:default/nobody-${run}`).me(), (err: WeirkeyError) => err.status === 401);
});
