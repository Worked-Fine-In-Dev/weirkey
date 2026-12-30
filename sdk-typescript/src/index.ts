/**
 * TypeScript client for the Weirkey API. Works in Node.js 22+, Deno and Bun; in a browser,
 * only from the API's own origin (the API sends no CORS headers).
 *
 * ```ts
 * import { Client } from "weirkey";
 *
 * const wk = new Client(); // WEIRKEY_API_URL and WEIRKEY_TOKEN from the environment
 * const req = await wk.request("restart the payments pods in staging", { wait: true });
 * if (req.status === "approved") await wk.execute(req.id);
 * ```
 */
import type { components } from "./schema.ts";

export type { components, paths } from "./schema.ts";

type Schemas = components["schemas"];
/** A request as the API returns it: `id`, `status`, `scope`, `decisions`, `approvals`, ... */
export type Request = Schemas["RequestOut"];
export type RequestStatus = Schemas["RequestStatus"];
export type Scope = Schemas["Scope"];
export type Actor = Schemas["ActorOut"];
export type ActorWithToken = Schemas["ActorWithToken"];
export type TokenInfo = Schemas["TokenInfo"];
export type ActorKind = Schemas["ActorKind"];
export type System = Schemas["SystemOut"];
export type Credential = Schemas["CredentialOut"];
export type EvidenceEvent = Schemas["EvidenceOut"];
export type Verification = Schemas["VerifyOut"];
export type Verdict = Schemas["ApprovalVerdict"];

/** Statuses in which a request is waiting on someone else's decision. */
export const WAITING: ReadonlySet<RequestStatus> = new Set(["scoped", "pending_approval"]);

/** The API rejected a call, or could not be reached (`status` is undefined). */
export class WeirkeyError extends Error {
  readonly status: number | undefined;
  readonly detail: unknown;

  constructor(message: string, status?: number, detail?: unknown, options?: ErrorOptions) {
    super(message, options);
    this.name = "WeirkeyError";
    this.status = status;
    this.detail = detail;
  }
}

/** `wait` gave up while the request was still waiting for a decision. */
export class WaitTimeoutError extends Error {
  readonly request: Request;

  constructor(request: Request) {
    super(`request ${request.id} is still ${request.status}`);
    this.name = "WaitTimeoutError";
    this.request = request;
  }
}

/** Build an explicit scope, e.g. `scope("kubernetes.scale", ["deployment/web"])`. */
export function scope(
  action: string,
  resources: string[],
  durationSeconds = 3600,
  params: Record<string, unknown> = {},
): Scope {
  return { action, resources, duration_seconds: durationSeconds, params };
}

export interface ClientOptions {
  /** Defaults to `WEIRKEY_API_URL`, then `http://localhost:8000`. */
  url?: string;
  /** Defaults to `WEIRKEY_TOKEN`. */
  token?: string;
  /** Per-call timeout. Default 60 seconds. */
  timeoutMs?: number;
  /** A `fetch` to use instead of the global one. */
  fetch?: typeof globalThis.fetch;
}

export interface RequestInput {
  /** What you need, in plain language. */
  text?: string;
  /** With `scope`: the system ID to scope the request to. */
  system?: string;
  scope?: Scope;
  justification?: string;
  /** For an agent: the ID of the human it is acting for. */
  onBehalfOf?: string;
}

export interface WaitOptions {
  /** Give up after this long and throw `WaitTimeoutError`. Default: wait indefinitely. */
  timeoutMs?: number;
  /** Default 2 seconds. */
  pollIntervalMs?: number;
  signal?: AbortSignal;
}

export interface RequestOptions extends WaitOptions {
  /** Wait until a pending request is decided. */
  wait?: boolean;
}

type Query = Record<string, string | number | boolean | undefined>;

interface CallOptions {
  body?: unknown;
  query?: Query;
  signal?: AbortSignal | undefined;
}

const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

/** True for https://, or http:// to this machine: the only URLs a token may be sent to. */
export function isSafeUrl(url: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return false;
  }
  return parsed.protocol === "https:" || (parsed.protocol === "http:" && LOOPBACK.has(parsed.hostname));
}

function env(name: string): string | undefined {
  const g = globalThis as { process?: { env?: Record<string, string | undefined> } };
  return g.process?.env?.[name] || undefined;
}

// IDs are encoded so a crafted ID can't reach a different endpoint ("<id>/execute?").
const seg = encodeURIComponent;

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason);
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/** Talks to a Weirkey server. */
export class Client {
  readonly url: string;
  #token: string;
  #timeoutMs: number;
  #fetch: typeof globalThis.fetch;

  constructor(options: ClientOptions = {}) {
    const url = options.url ?? env("WEIRKEY_API_URL") ?? "http://localhost:8000";
    if (!isSafeUrl(url)) {
      throw new WeirkeyError(
        `refusing to send your Weirkey token to ${url}: ` +
          "WEIRKEY_API_URL must be https://, or http:// to localhost",
      );
    }
    this.url = url.replace(/\/+$/, "");
    const token = options.token ?? env("WEIRKEY_TOKEN");
    if (!token) throw new WeirkeyError("set WEIRKEY_TOKEN to your Weirkey API token");
    this.#token = token;
    this.#timeoutMs = options.timeoutMs ?? 60_000;
    this.#fetch = options.fetch ?? globalThis.fetch.bind(globalThis);
  }

  async #call<T>(method: string, path: string, options: CallOptions = {}): Promise<T> {
    const url = new URL(this.url + path);
    for (const [key, value] of Object.entries(options.query ?? {})) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.#token}`,
      Accept: "application/json",
    };
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    const timeout = AbortSignal.timeout(this.#timeoutMs);
    const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;

    let resp: Response;
    let text: string;
    try {
      resp = await this.#fetch(url, {
        method,
        headers,
        body: options.body === undefined ? null : JSON.stringify(options.body),
        redirect: "manual",
        signal,
      });
      text = await resp.text();
    } catch (err) {
      if (options.signal?.aborted) throw options.signal.reason;
      const reason = err instanceof Error ? err.message : String(err);
      throw new WeirkeyError(`could not reach Weirkey: ${reason}`, undefined, undefined, {
        cause: err,
      });
    }
    // A redirect would drop the Authorization header; it usually means a wrong URL.
    if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {
      const location = resp.headers.get("location") ?? "another URL";
      throw new WeirkeyError(
        `${resp.status}: redirected to ${location}; check WEIRKEY_API_URL`,
        resp.status || undefined,
      );
    }
    if (!resp.ok) {
      let detail: unknown = text;
      try {
        const body: unknown = JSON.parse(text);
        if (body && typeof body === "object" && "detail" in body) detail = body.detail;
      } catch {
        // not JSON: keep the text
      }
      const message = typeof detail === "string" ? detail : JSON.stringify(detail);
      throw new WeirkeyError(`${resp.status}: ${message}`, resp.status, detail);
    }
    return JSON.parse(text) as T;
  }

  // Requests

  /**
   * Ask for access in plain language, or with an explicit `scope` and `system`.
   *
   * Policy decides at once: the returned `status` is `approved`, `denied`,
   * `pending_approval`, or `submitted` (no scope could be proposed; set one with
   * `setScope`). With `wait: true`, waits for a pending request to be decided.
   */
  async request(input: string | RequestInput, options: RequestOptions = {}): Promise<Request> {
    const ask = typeof input === "string" ? { text: input } : input;
    const body: Schemas["RequestCreate"] = {
      text: ask.text,
      justification: ask.justification,
      system_id: ask.system,
      scope: ask.scope,
      on_behalf_of_id: ask.onBehalfOf,
    };
    const req = await this.#call<Request>("POST", "/v1/requests", {
      body,
      signal: options.signal,
    });
    return options.wait ? this.#wait(req, options) : req;
  }

  /** Poll until the request is no longer waiting for a decision. */
  async wait(requestId: string, options: WaitOptions = {}): Promise<Request> {
    return this.#wait(await this.get(requestId, options.signal), options);
  }

  async #wait(current: Request, options: WaitOptions): Promise<Request> {
    const { timeoutMs, pollIntervalMs = 2000, signal } = options;
    const deadline = timeoutMs === undefined ? undefined : Date.now() + timeoutMs;
    let req = current;
    while (WAITING.has(req.status)) {
      let pause = pollIntervalMs;
      if (deadline !== undefined) {
        const remaining = deadline - Date.now();
        if (remaining <= 0) throw new WaitTimeoutError(req);
        pause = Math.min(pause, remaining);
      }
      await sleep(pause, signal);
      req = await this.get(req.id, signal);
    }
    return req;
  }

  get(requestId: string, signal?: AbortSignal): Promise<Request> {
    return this.#call("GET", `/v1/requests/${seg(requestId)}`, { signal });
  }

  /** Requests you can see, newest first. `mine` limits them to yours. */
  listRequests(
    options: { status?: RequestStatus; limit?: number; mine?: boolean } = {},
  ): Promise<Request[]> {
    const query: Query = { limit: options.limit ?? 100, status: options.status };
    if (options.mine) query.mine = true;
    return this.#call("GET", "/v1/requests", { query });
  }

  /** Scope a request Weirkey could not scope by itself; policy then decides. */
  setScope(requestId: string, system: string, scope: Scope): Promise<Request> {
    const body: Schemas["ScopeUpdate"] = { system_id: system, scope };
    return this.#call("POST", `/v1/requests/${seg(requestId)}/scope`, { body });
  }

  decide(requestId: string, verdict: Verdict, comment?: string): Promise<Request> {
    const body: Schemas["ApprovalCreate"] = { verdict, comment };
    return this.#call("POST", `/v1/requests/${seg(requestId)}/approvals`, { body });
  }

  approve(requestId: string, comment?: string): Promise<Request> {
    return this.decide(requestId, "approve", comment);
  }

  deny(requestId: string, comment?: string): Promise<Request> {
    return this.decide(requestId, "deny", comment);
  }

  /** Cancel your request; live access is revoked. */
  cancel(requestId: string): Promise<Request> {
    return this.#call("POST", `/v1/requests/${seg(requestId)}/cancel`);
  }

  /** Have Weirkey make the approved change itself (restart, scale, Terraform); no credentials. */
  execute(requestId: string): Promise<Request> {
    return this.#call("POST", `/v1/requests/${seg(requestId)}/execute`);
  }

  /** Collect the short-lived credential for an approved request. Works only once. */
  credentials(requestId: string): Promise<Credential> {
    return this.#call("POST", `/v1/requests/${seg(requestId)}/credentials`);
  }

  // Evidence

  /** Read evidence events in order. Without `requestId` this needs admin. */
  evidence(
    options: { requestId?: string; afterSeq?: number; limit?: number } = {},
  ): Promise<EvidenceEvent[]> {
    const query: Query = {
      after_seq: options.afterSeq ?? 0,
      limit: options.limit ?? 200,
      request_id: options.requestId,
    };
    return this.#call("GET", "/v1/evidence", { query });
  }

  /** Verify the evidence hash chain (admin). */
  verify(): Promise<Verification> {
    return this.#call("GET", "/v1/evidence/verify");
  }

  // Actors and systems

  whoami(): Promise<Actor> {
    return this.#call("GET", "/v1/actors/me");
  }

  actors(): Promise<Actor[]> {
    return this.#call("GET", "/v1/actors");
  }

  /** Create an actor (admin). The response's `token` is shown only once. */
  addActor(actor: {
    name: string;
    kind?: ActorKind;
    owner?: string;
    externalId?: string;
    admin?: boolean;
    approver?: boolean;
  }): Promise<ActorWithToken & { token: string }> {
    const body: Schemas["ActorCreate"] = {
      name: actor.name,
      kind: actor.kind ?? "human",
      owner_id: actor.owner,
      external_id: actor.externalId,
      is_admin: actor.admin ?? false,
      is_approver: actor.approver ?? false,
    };
    // The token is null only for an enrolled one (token_sha256), which this never sends.
    return this.#call("POST", "/v1/actors", { body });
  }

  /**
   * Change an actor (admin). Only the fields you pass are changed; pass
   * `externalId: null` to unlink the actor's identity or `owner: null` to make
   * an agent org-owned.
   */
  updateActor(
    actorId: string,
    changes: {
      externalId?: string | null;
      owner?: string | null;
      approver?: boolean;
      disabled?: boolean;
    },
  ): Promise<Actor> {
    const body: Schemas["ActorUpdate"] = {};
    if (changes.externalId !== undefined) body.external_id = changes.externalId;
    if (changes.owner !== undefined) body.owner_id = changes.owner;
    if (changes.approver !== undefined) body.is_approver = changes.approver;
    if (changes.disabled !== undefined) body.disabled = changes.disabled;
    return this.#call("PATCH", `/v1/actors/${seg(actorId)}`, { body });
  }

  /** Issue another API token for an actor (admin). */
  async issueToken(actorId: string, options: { expiresInDays?: number } = {}): Promise<string> {
    const body: Schemas["TokenCreate"] = { expires_in_days: options.expiresInDays ?? null };
    const result = await this.#call<Schemas["TokenOut"]>(
      "POST",
      `/v1/actors/${seg(actorId)}/tokens`,
      { body },
    );
    return result.token;
  }

  /**
   * An actor's API tokens (admin), or yours without `actorId`: when each
   * expires and was last used, never the token itself.
   */
  tokens(actorId?: string): Promise<TokenInfo[]> {
    const path = actorId ? `/v1/actors/${seg(actorId)}/tokens` : "/v1/actors/me/tokens";
    return this.#call("GET", path);
  }

  /** Revoke every API token an actor holds (admin). Returns how many were revoked. */
  async revokeTokens(actorId: string): Promise<number> {
    const result = await this.#call<Schemas["RevokedOut"]>(
      "DELETE",
      `/v1/actors/${seg(actorId)}/tokens`,
    );
    return result.revoked;
  }

  /** Revoke all your tokens and return a new one only you have seen. */
  async rotateToken(options: { expiresInDays?: number } = {}): Promise<string> {
    const body: Schemas["TokenCreate"] = { expires_in_days: options.expiresInDays ?? null };
    const result = await this.#call<Schemas["TokenOut"]>("POST", "/v1/actors/me/tokens", {
      body,
    });
    return result.token;
  }

  systems(): Promise<System[]> {
    return this.#call("GET", "/v1/systems");
  }

  /** Register a target system (admin). */
  addSystem(system: {
    name: string;
    kind: string;
    environment: string;
    config?: Record<string, unknown>;
  }): Promise<System> {
    const body: Schemas["SystemCreate"] = system;
    return this.#call("POST", "/v1/systems", { body });
  }
}
