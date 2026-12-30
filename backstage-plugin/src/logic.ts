import type { Actor, RequestStatus, WeirkeyRequest } from "./api.ts";

function involves(req: WeirkeyRequest, me: Actor): boolean {
  return req.requester_id === me.id || req.on_behalf_of_id === me.id;
}

/** Whether the request waits for your decision, which you make outside Backstage. */
export function canDecide(req: WeirkeyRequest, me: Actor): boolean {
  return (
    req.status === "pending_approval" &&
    me.kind === "human" &&
    (me.is_approver || me.is_admin) &&
    !involves(req, me) &&
    !req.approvals.some((a) => a.approver_id === me.id)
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
  const minutes = Math.round(scope.duration_seconds / 60);
  const time = minutes >= 60 && minutes % 60 === 0 ? `${minutes / 60} h` : `${minutes} min`;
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
