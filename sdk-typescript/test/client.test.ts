import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";

import { Client, type Request, WaitTimeoutError, WeirkeyError, scope } from "../src/index.ts";

interface Seen {
  method: string;
  url: string;
  headers: Record<string, string>;
  body: unknown;
}

type Reply = { status?: number; body?: unknown; headers?: Record<string, string> };

/** A fetch that records calls and answers from `replies` in order. */
function fake(...replies: (Reply | Error)[]) {
  const seen: Seen[] = [];
  const fetch = async (input: string | URL | globalThis.Request, init: RequestInit = {}) => {
    seen.push({
      method: init.method ?? "GET",
      url: String(input),
      headers: init.headers as Record<string, string>,
      body: typeof init.body === "string" ? JSON.parse(init.body) : init.body,
    });
    const reply = replies.shift() ?? {};
    if (reply instanceof Error) throw reply;
    const text = typeof reply.body === "string" ? reply.body : JSON.stringify(reply.body ?? {});
    return new Response(text, { status: reply.status ?? 200, headers: reply.headers ?? {} });
  };
  return { seen, fetch: fetch as typeof globalThis.fetch };
}

function req(status: Request["status"], id = "r1"): Request {
  return { id, status } as Request;
}

const saved = { url: process.env.WEIRKEY_API_URL, token: process.env.WEIRKEY_TOKEN };
afterEach(() => {
  for (const [key, value] of [
    ["WEIRKEY_API_URL", saved.url],
    ["WEIRKEY_TOKEN", saved.token],
  ] as const) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
});

describe("Client", () => {
  it("reads the URL and token from the environment", async () => {
    process.env.WEIRKEY_API_URL = "https://wk.example/";
    process.env.WEIRKEY_TOKEN = "t0k";
    const { seen, fetch } = fake({ body: { id: "a1" } });
    await new Client({ fetch }).whoami();
    assert.equal(seen[0]?.url, "https://wk.example/v1/actors/me");
    assert.equal(seen[0]?.headers.Authorization, "Bearer t0k");
  });

  it("never sends the token over plain http to another host", () => {
    for (const url of ["http://weirkey.test", "http://localhost.weirkey.test", "http://localhost@weirkey.test"]) {
      const { seen, fetch } = fake();
      assert.throws(() => new Client({ url, token: "wk_x", fetch }), /refusing to send your Weirkey token/);
      assert.equal(seen.length, 0);
    }
    process.env.WEIRKEY_API_URL = "http://weirkey.test";
    process.env.WEIRKEY_TOKEN = "wk_x";
    assert.throws(() => new Client(), WeirkeyError);
  });

  it("sends the token to https and loopback URLs", async () => {
    for (const url of ["https://weirkey.test", "http://127.0.0.1:8000", "http://localhost:8000", "http://[::1]:8000"]) {
      const { seen, fetch } = fake({ body: { id: "a1" } });
      await new Client({ url, token: "wk_x", fetch }).whoami();
      assert.equal(seen[0]?.headers.Authorization, "Bearer wk_x");
    }
  });

  it("needs a token", () => {
    delete process.env.WEIRKEY_TOKEN;
    assert.throws(() => new Client(), WeirkeyError);
  });

  it("sends requests with the API's field names", async () => {
    const { seen, fetch } = fake({ body: req("pending_approval") });
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await wk.request({
      system: "s1",
      scope: scope("kubernetes.scale", ["deployment/web"], 600, { replicas: 3 }),
      justification: "load",
      onBehalfOf: "h1",
    });
    assert.equal(seen[0]?.method, "POST");
    assert.equal(seen[0]?.headers["Content-Type"], "application/json");
    assert.deepEqual(seen[0]?.body, {
      justification: "load",
      system_id: "s1",
      scope: {
        action: "kubernetes.scale",
        resources: ["deployment/web"],
        duration_seconds: 600,
        params: { replicas: 3 },
      },
      on_behalf_of_id: "h1",
    });
  });

  it("encodes IDs so they can't reach another endpoint", async () => {
    const { seen, fetch } = fake({ body: req("cancelled") });
    await new Client({ url: "https://wk", token: "t", fetch }).cancel("r1/execute?x=");
    assert.equal(seen[0]?.url, "https://wk/v1/requests/r1%2Fexecute%3Fx%3D/cancel");
  });

  it("builds query strings and drops unset values", async () => {
    const { seen, fetch } = fake({ body: [] }, { body: [] });
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await wk.listRequests({ status: "approved", mine: true });
    await wk.evidence({ requestId: "r 1" });
    assert.equal(seen[0]?.url, "https://wk/v1/requests?limit=100&status=approved&mine=true");
    assert.equal(seen[1]?.url, "https://wk/v1/evidence?after_seq=0&limit=200&request_id=r+1");
  });

  it("changes only the actor fields given", async () => {
    const { seen, fetch } = fake({ body: {} }, { body: {} });
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await wk.updateActor("a1", { externalId: null });
    await wk.updateActor("a1", { approver: true });
    assert.equal(seen[0]?.method, "PATCH");
    assert.deepEqual(seen[0]?.body, { external_id: null });
    assert.deepEqual(seen[1]?.body, { is_approver: true });
  });

  it("raises the API's error detail with the status", async () => {
    const { fetch } = fake(
      { status: 403, body: { detail: "agents cannot approve" } },
      { status: 422, body: { detail: [{ msg: "bad" }] } },
      { status: 502, body: "Bad Gateway" },
    );
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await assert.rejects(wk.approve("r1"), { status: 403, message: "403: agents cannot approve" });
    await assert.rejects(wk.approve("r1"), { status: 422, detail: [{ msg: "bad" }] });
    await assert.rejects(wk.approve("r1"), { status: 502, message: "502: Bad Gateway" });
  });

  it("does not follow redirects, which would drop the token", async () => {
    const { seen, fetch } = fake({ status: 307, headers: { location: "https://elsewhere" } });
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await assert.rejects(wk.systems(), /307: redirected to https:\/\/elsewhere/);
    assert.equal(seen.length, 1);
  });

  it("wraps network failures", async () => {
    const { fetch } = fake(new TypeError("fetch failed"));
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    await assert.rejects(wk.systems(), {
      name: "WeirkeyError",
      status: undefined,
      message: "could not reach Weirkey: fetch failed",
    });
  });

  it("returns the new token values", async () => {
    const { seen, fetch } = fake(
      { body: { token: "new", expires_at: null } },
      { body: { revoked: 2 } },
      { body: { token: "other", expires_at: null } },
      { body: [] },
      { body: [] },
    );
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    assert.equal(await wk.rotateToken(), "new");
    assert.equal(await wk.revokeTokens("a1"), 2);
    assert.equal(await wk.issueToken("a1", { expiresInDays: 7 }), "other");
    assert.deepEqual(await wk.tokens("a1"), []);
    assert.deepEqual(await wk.tokens(), []);
    assert.deepEqual(seen[2]?.body, { expires_in_days: 7 });
    assert.deepEqual(
      seen.slice(3).map((s) => `${s.method} ${s.url}`),
      ["GET https://wk/v1/actors/a1/tokens", "GET https://wk/v1/actors/me/tokens"],
    );
  });
});

describe("waiting", () => {
  it("polls until the request is decided", async () => {
    const { seen, fetch } = fake(
      { body: req("pending_approval") },
      { body: req("pending_approval") },
      { body: req("approved") },
    );
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    const done = await wk.request("restart payments", { wait: true, pollIntervalMs: 1 });
    assert.equal(done.status, "approved");
    assert.deepEqual(
      seen.map((s) => `${s.method} ${s.url}`),
      ["POST https://wk/v1/requests", "GET https://wk/v1/requests/r1", "GET https://wk/v1/requests/r1"],
    );
  });

  it("does not wait on a request that was decided at once", async () => {
    const { seen, fetch } = fake({ body: req("denied") });
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    assert.equal((await wk.request("drop prod", { wait: true })).status, "denied");
    assert.equal(seen.length, 1);
  });

  it("gives up after the timeout with the last state", async () => {
    const { fetch } = fake(...Array.from({ length: 50 }, () => ({ body: req("scoped") })));
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    const err = await wk.wait("r1", { timeoutMs: 30, pollIntervalMs: 5 }).catch((e: unknown) => e);
    assert.ok(err instanceof WaitTimeoutError);
    assert.equal(err.request.status, "scoped");
  });

  it("stops when aborted", async () => {
    const { fetch } = fake(...Array.from({ length: 50 }, () => ({ body: req("pending_approval") })));
    const wk = new Client({ url: "https://wk", token: "t", fetch });
    const controller = new AbortController();
    const waiting = wk.wait("r1", { pollIntervalMs: 10_000, signal: controller.signal });
    setTimeout(() => controller.abort(new Error("stop")), 10);
    await assert.rejects(waiting, /stop/);
  });
});
