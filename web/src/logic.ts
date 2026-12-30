import type { Actor, RequestStatus, WeirkeyRequest } from "./api.ts";

const CANCELLABLE: ReadonlySet<RequestStatus> = new Set([
  "submitted",
  "scoped",
  "pending_approval",
  "approved",
  "executing",
]);

function involves(req: WeirkeyRequest, me: Actor): boolean {
  return req.requester_id === me.id || req.on_behalf_of_id === me.id;
}

// The root of trust can act as every admin it created, so the server refuses its verdicts.
const BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin";

/** Whether to offer Approve/Deny. The server makes the final call (e.g. for your own agents). */
export function canDecide(req: WeirkeyRequest, me: Actor): boolean {
  return (
    req.status === "pending_approval" &&
    me.kind === "human" &&
    (me.is_approver || me.is_admin) &&
    me.external_id !== BOOTSTRAP_EXTERNAL_ID &&
    !involves(req, me) &&
    !req.approvals.some((a) => a.approver_id === me.id)
  );
}

export function canCancel(req: WeirkeyRequest, me: Actor): boolean {
  return CANCELLABLE.has(req.status) && (me.is_admin || involves(req, me));
}

// Actions Weirkey carries out itself. The others hand out credentials, which the web UI never
// shows; collect those with the weirkey CLI or SDK.
const RUN_ACTIONS: ReadonlySet<string> = new Set([
  "kubernetes.rollout_restart",
  "kubernetes.scale",
  "terraform.plan",
  "terraform.apply",
  "terraform.destroy",
  "aws.apply",
  "aws.delete",
  "azure.apply",
  "azure.delete",
  "gcp.apply",
  "gcp.delete",
  "crossplane.apply",
  "crossplane.delete",
  "argocd.sync",
  "argocd.rollback",
  "flux.reconcile",
  "flux.suspend",
  "flux.resume",
]);

export function canExecute(req: WeirkeyRequest, me: Actor): boolean {
  return (
    req.status === "approved" && RUN_ACTIONS.has(req.scope?.action ?? "") && involves(req, me)
  );
}

// Characters that break lines or change how the text around them displays, such as U+202E: the
// same set the server's is_hidden refuses in resources. They show as visible escapes instead.
const HIDDEN = /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/gu;

function showHidden(text: string): string {
  return text.replace(HIDDEN, (c) => {
    const code = (c.codePointAt(0) ?? 0).toString(16);
    return code.length > 4 ? `\\U${code.padStart(8, "0")}` : `\\u${code.padStart(4, "0")}`;
  });
}

export function describeScope(req: WeirkeyRequest): string {
  const scope = req.scope;
  if (!scope) return "Scope not proposed yet";
  const seconds = scope.duration_seconds;
  // Exact, so approvers see the access they grant: never rounded down.
  const time =
    seconds % 3600 === 0
      ? `${seconds / 3600} h`
      : seconds % 60 === 0
        ? `${seconds / 60} min`
        : `${seconds} s`;
  // Parameters change what runs (e.g. replicas, workspace), so reviewers see all of them.
  // Names and values are JSON, so neither can pass for another parameter.
  const params = Object.entries(scope.params ?? {}).map(
    ([k, v]) => `${JSON.stringify(k)}=${JSON.stringify(v)}`,
  );
  const base = `${scope.action} on ${scope.resources.join(", ")} for ${time}`;
  return showHidden(params.length ? `${base} (${params.join(", ")})` : base);
}

export function policyReasons(req: WeirkeyRequest): string[] {
  return req.decisions.at(-1)?.reasons ?? [];
}

export function statusLabel(status: RequestStatus): string {
  return status.replace("_", " ");
}

/** Who an actor ID is, as far as this person can tell. */
export function actorLabel(id: string | null, me: Actor, names: ReadonlyMap<string, string>) {
  if (id === null) return "Weirkey";
  if (id === me.id) return "you";
  return names.get(id) ?? id.slice(0, 8);
}
