import assert from "node:assert/strict";
import { test } from "node:test";
import type { Actor, WeirkeyRequest } from "../src/api.ts";
import { canCancel, canDecide, canExecute, describeScope, policyReasons } from "../src/logic.ts";

const lee: Actor = { id: "lee", kind: "human", name: "lee", is_admin: false, is_approver: true };
const dev: Actor = { id: "dev", kind: "human", name: "dev", is_admin: false, is_approver: false };

function req(overrides: Partial<WeirkeyRequest> = {}): WeirkeyRequest {
  return {
    id: "r1",
    requester_id: "bot",
    on_behalf_of_id: "dev",
    raw_text: "restart payments",
    justification: null,
    system_id: "s1",
    scope: { action: "kubernetes.rollout_restart", resources: ["deployment/payments"], duration_seconds: 1800 },
    status: "pending_approval",
    expires_at: null,
    created_at: "2026-12-11T00:00:00Z",
    decisions: [{ outcome: "require_approval", reasons: ["production"] }],
    approvals: [],
    ...overrides,
  };
}

test("approvers can decide others' pending requests only", () => {
  assert.equal(canDecide(req(), lee), true);
  assert.equal(canDecide(req(), dev), false, "not an approver");
  assert.equal(canDecide(req({ requester_id: "lee" }), lee), false, "own request");
  assert.equal(canDecide(req({ on_behalf_of_id: "lee" }), lee), false, "on their behalf");
  assert.equal(canDecide(req({ status: "approved" }), lee), false);
  const voted = req({ approvals: [{ approver_id: "lee", verdict: "approve", comment: null }] });
  assert.equal(canDecide(voted, lee), false, "already voted");
  assert.equal(canDecide(req(), { ...lee, kind: "agent" }), false, "agents never approve");
});

test("the requester can cancel and run their own requests", () => {
  assert.equal(canCancel(req(), dev), true);
  assert.equal(canCancel(req(), lee), false);
  assert.equal(canCancel(req(), { ...lee, is_admin: true }), true);
  assert.equal(canCancel(req({ status: "completed" }), dev), false);
  assert.equal(canExecute(req(), dev), false);
  assert.equal(canExecute(req({ status: "approved" }), dev), true);
  assert.equal(canExecute(req({ status: "approved" }), lee), false);
  const logs = { action: "kubernetes.logs", resources: ["pod/x"], duration_seconds: 600 };
  assert.equal(canExecute(req({ status: "approved", scope: logs }), dev), false, "credentials");
});

test("describes the scope and policy reasons", () => {
  assert.equal(describeScope(req()), "kubernetes.rollout_restart on deployment/payments for 30 min");
  assert.equal(
    describeScope(req({ scope: { action: "a.b", resources: ["x", "y"], duration_seconds: 7200 } })),
    "a.b on x, y for 2 h",
  );
  assert.equal(describeScope(req({ scope: null })), "Scope not proposed yet");
  const scale = {
    action: "kubernetes.scale",
    resources: ["deployment/web"],
    duration_seconds: 600,
    params: { replicas: 0, labels: ["a"] },
  };
  assert.equal(
    describeScope(req({ scope: scale })),
    'kubernetes.scale on deployment/web for 10 min (replicas=0, labels=["a"])',
  );
  assert.deepEqual(policyReasons(req()), ["production"]);
  assert.deepEqual(policyReasons(req({ decisions: [] })), []);
});

test("the scope line quotes string params and shows hidden characters as escapes", () => {
  const tricky = req({
    scope: {
      action: "kubernetes.scale",
      resources: ["deployment/a"],
      duration_seconds: 3600,
      params: { note: "\u202e x\u2066", replicas: 50, "k\u2028": ["\u200b"] },
    },
  });
  const line = describeScope(tricky);
  assert.equal(
    line,
    'kubernetes.scale on deployment/a for 1 h (note="\\u202e x\\u2066", replicas=50, k\\u2028=["\\u200b"])',
  );
  assert.doesNotMatch(line, /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u);
  const looksLikeTwo = req({ scope: { ...tricky.scope!, params: { workspace: "dev, replicas=1" } } });
  assert.match(describeScope(looksLikeTwo), /\(workspace="dev, replicas=1"\)$/);
});
