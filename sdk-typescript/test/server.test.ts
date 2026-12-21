// Runs against a real Weirkey server when WEIRKEY_TEST_URL, WEIRKEY_TEST_TOKEN and
// WEIRKEY_TEST_OPS_TOKEN (two admins the bootstrap admin created before it was unset) are set,
// as in CI (scripts/e2e-server.sh). Production restarts need approval by policy; no cluster is used.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { it } from "node:test";

import { Client, WeirkeyError } from "../src/index.ts";

const url = process.env.WEIRKEY_TEST_URL;
const token = process.env.WEIRKEY_TEST_TOKEN;
const opsToken = process.env.WEIRKEY_TEST_OPS_TOKEN;

it("an agent asks, its owner can't approve, an approver does", { skip: !url || !token || !opsToken }, async () => {
  const admin = new Client({ url, token });
  const run = randomUUID().slice(0, 8);
  const system = await admin.addSystem({
    name: `ts-${run}`,
    kind: "kubernetes",
    environment: "production",
  });
  const dev = await admin.addActor({ name: `dev-${run}` });
  // Whoever issues a token could use it, so a second admin sets up the approver.
  const lee = await new Client({ url, token: opsToken }).addActor({
    name: `lee-${run}`,
    approver: true,
  });
  const bot = await admin.addActor({ name: `bot-${run}`, kind: "agent", owner: dev.id });

  const agent = new Client({ url, token: bot.token });
  const req = await agent.request({
    text: "restart the payments pods in production for 30 minutes",
    system: system.id,
  });
  assert.equal(req.status, "pending_approval");
  assert.equal(req.scope?.action, "kubernetes.rollout_restart");

  await assert.rejects(agent.approve(req.id), (err: unknown) => {
    return err instanceof WeirkeyError && err.status === 403;
  });
  await assert.rejects(new Client({ url, token: dev.token }).approve(req.id), { status: 403 });

  const waiting = agent.wait(req.id, { pollIntervalMs: 100, timeoutMs: 10_000 });
  await new Client({ url, token: lee.token }).approve(req.id, "ok");
  assert.equal((await waiting).status, "approved");

  const events = await agent.evidence({ requestId: req.id });
  assert.ok(events.some((e) => e.event_type === "approval.recorded"), JSON.stringify(events));
  assert.equal((await admin.verify()).valid, true);
});
