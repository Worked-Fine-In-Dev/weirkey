import assert from "node:assert/strict";
import { test } from "node:test";

import type { Actor, WeirkeyRequest } from "../src/api.ts";
import { errorMessage } from "../src/api.ts";
import {
  actorLabel,
  canCancel,
  canDecide,
  canExecute,
  describeScope,
  policyReasons,
} from "../src/logic.ts";

const lee: Actor = { id: "lee", kind: "human", name: "Lee", is_admin: false, is_approver: true };
const dana: Actor = { id: "dana", kind: "human", name: "Dana", is_admin: false, is_approver: false };

function req(overrides: Partial<WeirkeyRequest> = {}): WeirkeyRequest {
  return {
    id: "r1",
    requester_id: "dana",
    on_behalf_of_id: null,
    raw_text: "restart checkout",
    justification: null,
    system_id: "s1",
    scope: {
      action: "kubernetes.rollout_restart",
      resources: ["deployment/checkout"],
      duration_seconds: 3600,
    },
    status: "pending_approval",
    expires_at: null,
    execution: null,
    created_at: "2026-01-01T00:00:00Z",
    decisions: [{ outcome: "require_approval", reasons: ["prod needs a human"], created_at: "" }],
    approvals: [],
    ...overrides,
  };
}

test("approvers decide others' pending requests, never their own or twice", () => {
  assert.equal(canDecide(req(), lee), true);
  assert.equal(canDecide(req(), dana), false);
  assert.equal(canDecide(req({ requester_id: "lee" }), lee), false);
  assert.equal(canDecide(req({ on_behalf_of_id: "lee" }), lee), false);
  const voted = req({ approvals: [{ approver_id: "lee", verdict: "approve", comment: null, created_at: "" }] });
  assert.equal(canDecide(voted, lee), false);
  assert.equal(canDecide(req({ status: "approved" }), lee), false);
  const bootstrap: Actor = { ...lee, id: "root", is_admin: true, external_id: "weirkey:bootstrap-admin" };
  assert.equal(canDecide(req(), bootstrap), false);
});

test("requesters cancel open requests and run approved changes", () => {
  assert.equal(canCancel(req(), dana), true);
  assert.equal(canCancel(req(), lee), false);
  assert.equal(canCancel(req({ status: "completed" }), dana), false);
  assert.equal(canExecute(req({ status: "approved" }), dana), true);
  assert.equal(canExecute(req({ status: "approved" }), lee), false);
  const creds = req({ status: "approved", scope: { action: "kubernetes.logs", resources: ["pod/x"], duration_seconds: 60 } });
  assert.equal(canExecute(creds, dana), false);
  const cloud = req({ status: "approved", scope: { action: "aws.apply", resources: ["buckets.s3.services.k8s.aws/b"], duration_seconds: 60 } });
  assert.equal(canExecute(cloud, dana), true);
});

test("scopes and reasons read plainly", () => {
  assert.equal(describeScope(req()), "kubernetes.rollout_restart on deployment/checkout for 1 h");
  const scaled = req({
    scope: { action: "kubernetes.scale", resources: ["deployment/a"], duration_seconds: 900, params: { replicas: 3 } },
  });
  assert.equal(describeScope(scaled), 'kubernetes.scale on deployment/a for 15 min ("replicas"=3)');
  const odd = req({ scope: { action: "kubernetes.logs", resources: ["pod/x"], duration_seconds: 3629 } });
  assert.equal(describeScope(odd), "kubernetes.logs on pod/x for 3629 s");
  assert.equal(describeScope(req({ scope: null })), "Scope not proposed yet");
  assert.deepEqual(policyReasons(req()), ["prod needs a human"]);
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
    'kubernetes.scale on deployment/a for 1 h ("note"="\\u202e x\\u2066", "replicas"=50, "k\\u2028"=["\\u200b"])',
  );
  assert.doesNotMatch(line, /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u);
  const looksLikeTwo = req({ scope: { ...tricky.scope!, params: { workspace: "dev, replicas=1" } } });
  assert.match(describeScope(looksLikeTwo), /\("workspace"="dev, replicas=1"\)$/);
});

test("actors show as you, a name, or a short ID", () => {
  const names = new Map([["dana", "Dana"]]);
  assert.equal(actorLabel("lee", lee, names), "you");
  assert.equal(actorLabel("dana", lee, names), "Dana");
  assert.equal(actorLabel("0123456789abcdef", lee, names), "01234567");
  assert.equal(actorLabel(null, lee, names), "Weirkey");
});

test("API errors show the server's detail", () => {
  assert.equal(errorMessage(403, { detail: "segregation of duties" }), "segregation of duties");
  assert.equal(errorMessage(422, { detail: [{ msg: "too long" }, { msg: "bad" }] }), "too long; bad");
  assert.equal(errorMessage(502, null), "request failed (HTTP 502)");
});

test("the scope line quotes param names so a crafted name can't hide a real param", () => {
  const disguised = req({
    scope: {
      action: "kubernetes.scale",
      resources: ["deployment/a"],
      duration_seconds: 3600,
      params: { 'reason="was': true, replicas: 500, 'before" , replicas': 1 },
    },
  });
  assert.equal(
    describeScope(disguised),
    'kubernetes.scale on deployment/a for 1 h ("reason=\\"was"=true, "replicas"=500, "before\\" , replicas"=1)',
  );
});
