import assert from "node:assert/strict";
import { generateKeyPairSync, verify } from "node:crypto";
import { Readable } from "node:stream";
import { test } from "node:test";
import { ASSERTION_ISSUER, ASSERTION_TYPE, createWeirkeyHandler } from "../src/handler.ts";

const { privateKey, publicKey } = generateKeyPairSync("ed25519");
const BASE = "https://weirkey.example.com";

type Call = { url: string; init: RequestInit };
type Principal = { type: "user"; userEntityRef: string } | { type: "service"; subject: string };

class NotAllowedError extends Error {}

function httpAuth(principal: Principal, allowed: string[][] = []) {
  return {
    credentials: async (_req: unknown, options?: { allow?: string[] }) => {
      allowed.push(options?.allow ?? []);
      if (!options?.allow?.includes(principal.type)) throw new NotAllowedError(principal.type);
      return { $$type: "@backstage/BackstageCredentials", principal } as any;
    },
  };
}

function setup(options: { principal?: Principal; responses?: (Response | Error)[] } = {}) {
  const calls: Call[] = [];
  const allowed: string[][] = [];
  const responses = options.responses ?? [];
  const handler = createWeirkeyHandler({
    httpAuth: httpAuth(options.principal ?? { type: "user", userEntityRef: "user:default/jane" }, allowed),
    baseUrl: `${BASE}/`,
    privateKey: privateKey.export({ format: "pem", type: "pkcs8" }).toString(),
    fetch: async (input, init) => {
      calls.push({ url: String(input), init: init ?? {} });
      const next = responses.shift() ?? json({});
      if (next instanceof Error) throw next;
      return next;
    },
  });
  return { handler, calls, allowed };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

/** Runs the handler as Express would at /api/weirkey: `url` is relative to the plugin. */
async function call(
  handler: ReturnType<typeof setup>["handler"],
  method: string,
  url: string,
  body?: string,
): Promise<{ next: boolean; error?: unknown; status?: number; body?: string }> {
  const req = Object.assign(Readable.from(body === undefined ? [] : [Buffer.from(body)]), {
    method,
    url,
    headers: { authorization: "Bearer backstage-user-token", cookie: "session=1" },
  });
  return new Promise((resolve) => {
    const res = {
      statusCode: 200,
      setHeader() {},
      end(text: string) {
        resolve({ next: false, status: this.statusCode, body: text });
      },
    };
    handler(req as any, res as any, (error?: unknown) => resolve({ next: true, error }));
  });
}

function claimsOf(init: RequestInit): Record<string, any> {
  const auth = (init.headers as Record<string, string>).Authorization ?? "";
  const [head, body, sig] = auth.replace(/^Bearer /, "").split(".") as [string, string, string];
  assert.ok(verify(null, Buffer.from(`${head}.${body}`), publicKey, Buffer.from(sig, "base64url")));
  assert.deepEqual(JSON.parse(Buffer.from(head, "base64url").toString()), {
    alg: "EdDSA",
    typ: ASSERTION_TYPE,
  });
  return JSON.parse(Buffer.from(body, "base64url").toString());
}

test("calls Weirkey with a signed assertion instead of the user's Backstage token", async () => {
  const { handler, calls, allowed } = setup({ responses: [json({ id: "a1" })] });
  const out = await call(handler, "GET", "/v1/actors/me");
  assert.deepEqual(out, { next: false, status: 200, body: '{"id":"a1"}' });
  assert.deepEqual(allowed, [["user"]]);
  assert.equal(calls[0]?.url, `${BASE}/v1/actors/me`);
  assert.equal(calls[0]?.init.redirect, "manual");
  const headers = calls[0]?.init.headers as Record<string, string>;
  assert.deepEqual(Object.keys(headers).sort(), ["Accept", "Authorization"]);
  assert.ok(!headers.Authorization?.includes("backstage-user-token"));
  const claims = claimsOf(calls[0]!.init);
  assert.equal(claims.iss, ASSERTION_ISSUER);
  assert.equal(claims.aud, "weirkey");
  assert.equal(claims.sub, "user:default/jane");
  assert.equal(claims.htm, "GET");
  assert.equal(claims.htu, "/v1/actors/me");
  assert.equal(claims.exp - claims.iat, 60);
});

test("each assertion names its own method and path, without the query", async () => {
  const { handler, calls } = setup();
  await call(handler, "GET", "/v1/requests?status=pending_approval&mine=true");
  await call(handler, "POST", "/v1/requests", '{"text":"read logs"}');
  assert.equal(calls[0]?.url, `${BASE}/v1/requests?status=pending_approval&mine=true`);
  assert.equal(claimsOf(calls[0]!.init).htu, "/v1/requests");
  assert.equal(calls[1]?.init.body, '{"text":"read logs"}');
  assert.equal((calls[1]?.init.headers as Record<string, string>)["Content-Type"], "application/json");
  assert.equal(claimsOf(calls[1]!.init).htm, "POST");
  assert.equal(claimsOf(calls[1]!.init).htu, "/v1/requests");
});

test("no timeout unless one is set", async () => {
  const { handler, calls } = setup();
  await call(handler, "GET", "/v1/requests");
  assert.equal(calls[0]?.init.signal, undefined);
  assert.equal(calls[0]?.init.body, undefined);
});

test("passes on only the calls the frontend plugin makes", async () => {
  const { handler, calls } = setup();
  for (const [method, url] of [
    ["GET", "/v1/evidence"],
    ["POST", "/v1/actors/me/tokens"],
    ["POST", "/v1/actors"],
    ["DELETE", "/v1/requests/r1"],
    ["GET", "/v1/requests/r1/approvals"],
    ["POST", "/v1/requests/r1/scope"],
    ["POST", "/v1/requests/r1/credentials"],
    ["POST", "/v1/requests/x"],
    ["GET", "/v1/actors/me/"],
  ] as const) {
    assert.deepEqual(await call(handler, method, url), { next: true, error: undefined }, `${method} ${url}`);
  }
  assert.equal(calls.length, 0);
});

test("approving, running and cancelling aren't passed on, even for a signed-in user", async () => {
  // Backstage forwards the user's token to proxy targets and other backend plugins, so whoever
  // holds it could call these through the plugin. Approvers use the web UI or Slack instead.
  const { handler, calls } = setup();
  for (const [url, body] of [
    ["/v1/requests/r1/approvals", '{"verdict":"approve"}'],
    ["/v1/requests/r1/approvals", '{"verdict":"deny"}'],
    ["/v1/requests/r1/execute", undefined],
    ["/v1/requests/r1/cancel", undefined],
  ] as const) {
    assert.deepEqual(await call(handler, "POST", url, body), { next: true, error: undefined }, url);
  }
  assert.equal(calls.length, 0);
});

test("only signed-in users get through", async () => {
  const { handler, calls } = setup({ principal: { type: "service", subject: "plugin:catalog" } });
  const out = await call(handler, "POST", "/v1/requests", '{"text":"read logs"}');
  assert.ok(out.next && out.error instanceof NotAllowedError);
  assert.equal(calls.length, 0);
});

test("Weirkey's errors pass through; redirects and failures don't", async () => {
  const { handler } = setup({
    responses: [
      json({ detail: "no such system" }, 404),
      new Response(null, { status: 302, headers: { Location: "https://evil.example/" } }),
      new TypeError("fetch failed"),
    ],
  });
  assert.deepEqual(await call(handler, "POST", "/v1/requests", "{}"), {
    next: false,
    status: 404,
    body: '{"detail":"no such system"}',
  });
  assert.equal((await call(handler, "GET", "/v1/systems")).status, 502);
  assert.deepEqual(await call(handler, "GET", "/v1/systems"), {
    next: false,
    status: 502,
    body: '{"detail":"could not reach Weirkey"}',
  });
});

test("large bodies are refused", async () => {
  const { handler, calls } = setup();
  const out = await call(handler, "POST", "/v1/requests", "x".repeat(65 * 1024));
  assert.equal(out.status, 413);
  assert.equal(calls.length, 0);
});

test("the key must be an Ed25519 private key", () => {
  const ec = generateKeyPairSync("ec", { namedCurve: "P-256" });
  for (const key of [ec.privateKey, publicKey]) {
    assert.throws(
      () => createWeirkeyHandler({ httpAuth: httpAuth({ type: "user", userEntityRef: "u" }), baseUrl: BASE, privateKey: key }),
      /Ed25519 private key/,
    );
  }
});
