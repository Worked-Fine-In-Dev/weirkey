import { createApiRef, type DiscoveryApi, type FetchApi } from "@backstage/frontend-plugin-api";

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
  created_at: string;
  decisions: { outcome: string; reasons: string[] }[];
  approvals: { approver_id: string; verdict: "approve" | "deny"; comment: string | null }[];
}

export interface Actor {
  id: string;
  kind: "human" | "agent";
  name: string;
  is_admin: boolean;
  is_approver: boolean;
}

export interface System {
  id: string;
  name: string;
  kind: string;
  environment: string;
}

export interface NewRequest {
  text: string;
  systemId?: string;
  justification?: string;
}

export interface WeirkeyApi {
  me(): Promise<Actor>;
  systems(): Promise<System[]>;
  requests(options?: { status?: RequestStatus; mine?: boolean }): Promise<WeirkeyRequest[]>;
  request(input: NewRequest): Promise<WeirkeyRequest>;
  decide(id: string, verdict: "approve" | "deny", comment?: string): Promise<WeirkeyRequest>;
  cancel(id: string): Promise<WeirkeyRequest>;
  execute(id: string): Promise<WeirkeyRequest>;
}

export const weirkeyApiRef = createApiRef<WeirkeyApi>({ id: "plugin.weirkey" });

export class WeirkeyError extends Error {
  readonly status: number | undefined;

  constructor(message: string, status?: number) {
    super(message);
    this.name = "WeirkeyError";
    this.status = status;
  }
}

const seg = encodeURIComponent;

/**
 * Calls Weirkey through the Backstage proxy as the signed-in user. The proxy endpoint must use
 * `credentials: forward`, so Weirkey receives the user's Backstage token and acts as their actor,
 * and must set the `X-Weirkey-Proxy` header to Weirkey's proxy secret: Weirkey ignores Backstage
 * tokens without it, since Backstage forwards the same token to other proxy targets.
 */
export class WeirkeyClient implements WeirkeyApi {
  readonly #discovery: Pick<DiscoveryApi, "getBaseUrl">;
  readonly #fetch: Pick<FetchApi, "fetch">;
  readonly #proxyPath: string;

  constructor(options: {
    discoveryApi: Pick<DiscoveryApi, "getBaseUrl">;
    fetchApi: Pick<FetchApi, "fetch">;
    proxyPath?: string;
  }) {
    this.#discovery = options.discoveryApi;
    this.#fetch = options.fetchApi;
    this.#proxyPath = options.proxyPath ?? "/weirkey";
  }

  me(): Promise<Actor> {
    return this.#call("GET", "/v1/actors/me");
  }

  systems(): Promise<System[]> {
    return this.#call("GET", "/v1/systems");
  }

  requests(options: { status?: RequestStatus; mine?: boolean } = {}): Promise<WeirkeyRequest[]> {
    const query = new URLSearchParams();
    if (options.status) query.set("status", options.status);
    if (options.mine) query.set("mine", "true");
    const qs = query.size ? `?${query}` : "";
    return this.#call("GET", `/v1/requests${qs}`);
  }

  request(input: NewRequest): Promise<WeirkeyRequest> {
    return this.#call("POST", "/v1/requests", {
      text: input.text,
      system_id: input.systemId ?? null,
      justification: input.justification ?? null,
    });
  }

  decide(id: string, verdict: "approve" | "deny", comment?: string): Promise<WeirkeyRequest> {
    return this.#call("POST", `/v1/requests/${seg(id)}/approvals`, {
      verdict,
      comment: comment ?? null,
    });
  }

  cancel(id: string): Promise<WeirkeyRequest> {
    return this.#call("POST", `/v1/requests/${seg(id)}/cancel`);
  }

  execute(id: string): Promise<WeirkeyRequest> {
    return this.#call("POST", `/v1/requests/${seg(id)}/execute`);
  }

  async #call<T>(method: string, path: string, body?: unknown): Promise<T> {
    const base = await this.#discovery.getBaseUrl("proxy");
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    let resp: Response;
    try {
      resp = await this.#fetch.fetch(`${base}${this.#proxyPath}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        redirect: "manual",
      });
    } catch (err) {
      throw new WeirkeyError(`could not reach Weirkey: ${(err as Error).message}`);
    }
    if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {
      throw new WeirkeyError("Weirkey redirected the request; check the proxy target", resp.status);
    }
    if (!resp.ok) throw new WeirkeyError(await detail(resp), resp.status);
    return (await resp.json()) as T;
  }
}

async function detail(resp: Response): Promise<string> {
  const text = await resp.text();
  let message = text || resp.statusText;
  try {
    const parsed = JSON.parse(text) as { detail?: unknown };
    if (typeof parsed.detail === "string") message = parsed.detail;
    else if (parsed.detail !== undefined) message = JSON.stringify(parsed.detail);
  } catch {
    // not JSON; keep the raw text
  }
  if (resp.status === 401) {
    message += ". Ask a Weirkey admin to link your Backstage user to your actor.";
  }
  return `${resp.status}: ${message}`;
}
