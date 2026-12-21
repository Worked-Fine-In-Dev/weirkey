import assert from "node:assert/strict";
import { test } from "node:test";
import { WeirkeyClient, WeirkeyError } from "../src/api.ts";

type Call = { url: string; init: RequestInit };

function client(responses: Response[]) {
  const calls: Call[] = [];
  const api = new WeirkeyClient({
    discoveryApi: { getBaseUrl: async (id: string) => `https://backstage.example.com/api/${id}` },
    fetchApi: {
      fetch: async (input: RequestInfo | URL, init?: RequestInit) => {
        calls.push({ url: String(input), init: init ?? {} });
        const next = responses.shift();
        if (!next) throw new Error("no response queued");
        return next;
      },
    },
  });
  return { api, calls };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

test("calls Weirkey through the backend plugin", async () => {
  const { api, calls } = client([json({ id: "a1" }), json([])]);
  assert.deepEqual(await api.me(), { id: "a1" });
  await api.requests({ status: "pending_approval", mine: true });
  assert.equal(calls[0]?.url, "https://backstage.example.com/api/weirkey/v1/actors/me");
  assert.equal(
    calls[1]?.url,
    "https://backstage.example.com/api/weirkey/v1/requests?status=pending_approval&mine=true",
  );
  assert.equal(calls[0]?.init.redirect, "manual");
});

test("sends API field names", async () => {
  const { api, calls } = client([json({})]);
  await api.request({ text: "read logs", systemId: "s1" });
  assert.equal(calls[0]?.url, "https://backstage.example.com/api/weirkey/v1/requests");
  assert.deepEqual(JSON.parse(String(calls[0]?.init.body)), {
    text: "read logs",
    system_id: "s1",
    justification: null,
  });
});

test("offers no way to approve, run or cancel", () => {
  const { api } = client([]);
  for (const name of ["decide", "execute", "cancel"]) {
    assert.equal((api as unknown as Record<string, unknown>)[name], undefined, name);
  }
});

test("errors carry the status and the API detail", async () => {
  const { api } = client([json({ detail: "no such system" }, 404)]);
  await assert.rejects(api.request({ text: "read logs", systemId: "s9" }), (err: WeirkeyError) => {
    assert.equal(err.status, 404);
    assert.equal(err.message, "404: no such system");
    return true;
  });
});

test("an unlinked user is told how to get linked", async () => {
  const { api } = client([json({ detail: "missing or invalid token" }, 401)]);
  await assert.rejects(api.me(), /link your Backstage user/);
});

test("redirects are refused", async () => {
  const { api } = client([new Response(null, { status: 302, headers: { Location: "/x" } })]);
  await assert.rejects(api.systems(), (err: WeirkeyError) => err.status === 302);
});

test("network failures are wrapped", async () => {
  const api = new WeirkeyClient({
    discoveryApi: { getBaseUrl: async () => "https://b" },
    fetchApi: {
      fetch: async () => {
        throw new TypeError("fetch failed");
      },
    },
  });
  await assert.rejects(api.me(), /could not reach Weirkey: fetch failed/);
});
