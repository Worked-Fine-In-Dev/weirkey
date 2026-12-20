export type RequestStatus =
  | "submitted"
  | "scoped"
  | "pending_approval"
  | "approved"
  | "denied"
  | "executing"
  | "completed"
  | "failed"
  | "expired"
  | "cancelled";

export interface Scope {
  action: string;
  resources: string[];
  duration_seconds: number;
  params?: Record<string, unknown>;
}

export interface Decision {
  outcome: string;
  reasons: string[];
  created_at: string;
}

export interface Approval {
  approver_id: string;
  verdict: "approve" | "deny";
  comment: string | null;
  created_at: string;
}

export interface WeirkeyRequest {
  id: string;
  requester_id: string;
  on_behalf_of_id: string | null;
  raw_text: string | null;
  justification: string | null;
  system_id: string | null;
  scope: Scope | null;
  status: RequestStatus;
  expires_at: string | null;
  execution: Record<string, unknown> | null;
  created_at: string;
  decisions: Decision[];
  approvals: Approval[];
}

export interface Actor {
  id: string;
  kind: "human" | "agent";
  name: string;
  external_id?: string | null;
  is_admin: boolean;
  is_approver: boolean;
}

export interface System {
  id: string;
  name: string;
  kind: string;
  environment: string;
}

export interface EvidenceEvent {
  seq: number;
  event_type: string;
  request_id: string | null;
  actor_id: string | null;
  payload: Record<string, unknown>;
  created_at: string;
}

export interface Verify {
  valid: boolean;
  events_checked: number;
  first_invalid_seq: number | null;
  error: string | null;
  keyed: boolean;
}

export interface OidcConfig {
  issuer: string;
  client_id: string;
}

export interface NewRequest {
  text: string;
  system_id: string | null;
  justification: string | null;
}

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** A readable message from a Weirkey error response. */
export function errorMessage(status: number, body: unknown): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d: { msg?: unknown }) => (typeof d?.msg === "string" ? d.msg : JSON.stringify(d)))
      .join("; ");
  }
  return `request failed (HTTP ${status})`;
}

const seg = encodeURIComponent;

async function call<T>(base: string, path: string, init: RequestInit): Promise<T> {
  const resp = await fetch(new URL(path, base), {
    ...init,
    credentials: "omit",
    cache: "no-store",
    redirect: "error",
  });
  const body: unknown = await resp.json().catch(() => null);
  if (!resp.ok) throw new ApiError(errorMessage(resp.status, body), resp.status);
  return body as T;
}

/** How people sign in. Needs no token. */
export async function oidcConfig(base: string): Promise<OidcConfig | null> {
  const body = await call<{ oidc: OidcConfig | null }>(base, "v1/auth/config", {});
  return body.oidc;
}

/** The Weirkey API, called as the person signed in. `base` is the server's URL. */
export class Api {
  readonly #base: string;
  readonly #token: string;

  constructor(base: string, token: string) {
    this.#base = base;
    this.#token = token;
  }

  me(): Promise<Actor> {
    return this.#call("GET", "v1/actors/me");
  }

  actors(): Promise<Actor[]> {
    return this.#call("GET", "v1/actors");
  }

  systems(): Promise<System[]> {
    return this.#call("GET", "v1/systems");
  }

  requests(options: { status?: RequestStatus; mine?: boolean } = {}): Promise<WeirkeyRequest[]> {
    const query = new URLSearchParams();
    if (options.status) query.set("status", options.status);
    if (options.mine) query.set("mine", "true");
    query.set("limit", "500");
    return this.#call("GET", `v1/requests?${query}`);
  }

  get(id: string): Promise<WeirkeyRequest> {
    return this.#call("GET", `v1/requests/${seg(id)}`);
  }

  ask(input: NewRequest): Promise<WeirkeyRequest> {
    return this.#call("POST", "v1/requests", input);
  }

  decide(id: string, verdict: "approve" | "deny", comment: string | null): Promise<WeirkeyRequest> {
    return this.#call("POST", `v1/requests/${seg(id)}/approvals`, { verdict, comment });
  }

  cancel(id: string): Promise<WeirkeyRequest> {
    return this.#call("POST", `v1/requests/${seg(id)}/cancel`);
  }

  execute(id: string): Promise<WeirkeyRequest> {
    return this.#call("POST", `v1/requests/${seg(id)}/execute`);
  }

  evidence(requestId: string): Promise<EvidenceEvent[]> {
    return this.#call("GET", `v1/evidence?request_id=${seg(requestId)}&limit=1000`);
  }

  verify(): Promise<Verify> {
    return this.#call("GET", "v1/evidence/verify");
  }

  #call<T>(method: string, path: string, body?: unknown): Promise<T> {
    const headers: Record<string, string> = {
      Accept: "application/json",
      Authorization: `Bearer ${this.#token}`,
    };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return call(this.#base, path, {
      method,
      headers,
      body: body === undefined ? null : JSON.stringify(body),
    });
  }
}
