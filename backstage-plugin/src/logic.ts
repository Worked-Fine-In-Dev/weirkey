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

/** Whether to offer Approve/Deny. The server makes the final call (e.g. for your own agents). */
export function canDecide(req: WeirkeyRequest, me: Actor): boolean {
  return (
    req.status === "pending_approval" &&
    me.kind === "human" &&
    (me.is_approver || me.is_admin) &&
    !involves(req, me) &&
    !req.approvals.some((a) => a.approver_id === me.id)
  );
}

export function canCancel(req: WeirkeyRequest, me: Actor): boolean {
  return CANCELLABLE.has(req.status) && (me.is_admin || involves(req, me));
}

export function canExecute(req: WeirkeyRequest, me: Actor): boolean {
  return req.status === "approved" && involves(req, me);
}

export function describeScope(req: WeirkeyRequest): string {
  const scope = req.scope;
  if (!scope) return "Scope not proposed yet";
  const minutes = Math.round(scope.duration_seconds / 60);
  const time = minutes >= 60 && minutes % 60 === 0 ? `${minutes / 60} h` : `${minutes} min`;
  return `${scope.action} on ${scope.resources.join(", ")} for ${time}`;
}

export function policyReasons(req: WeirkeyRequest): string[] {
  return req.decisions.at(-1)?.reasons ?? [];
}

export function statusLabel(status: RequestStatus): string {
  return status.replace("_", " ");
}
