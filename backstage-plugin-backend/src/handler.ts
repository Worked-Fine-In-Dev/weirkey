import { createPrivateKey, type KeyObject, sign } from "node:crypto";
import type { IncomingMessage } from "node:http";
import type { HttpAuthService, HttpRouterService } from "@backstage/backend-plugin-api";

export const ASSERTION_TYPE = "vnd.weirkey.backstage";
export const ASSERTION_ISSUER = "backstage-plugin-weirkey-backend";
export const ASSERTION_LIFETIME_SECONDS = 60;
const MAX_BODY_BYTES = 64 * 1024;

/**
 * The Weirkey calls the frontend plugin makes; the handler passes on nothing else. No approving,
 * running or cancelling: Backstage forwards the user's token to proxy endpoints and other backend
 * plugins, and any of them could send it here.
 */
const ROUTES: readonly (readonly [string, RegExp])[] = [
  ["GET", /^\/v1\/actors\/me$/],
  ["GET", /^\/v1\/systems$/],
  ["GET", /^\/v1\/requests$/],
  ["POST", /^\/v1\/requests$/],
];

type Handler = Parameters<HttpRouterService["use"]>[0];
type Req = Parameters<HttpAuthService["credentials"]>[0];

export interface WeirkeyHandlerOptions {
  httpAuth: Pick<HttpAuthService, "credentials">;
  /** Weirkey's root URL. */
  baseUrl: string;
  /** The Ed25519 private key (PEM) whose public key Weirkey has. */
  privateKey: string | KeyObject;
  fetch?: typeof fetch;
  /** Unset by default. */
  timeoutMs?: number;
}

/**
 * Calls Weirkey for the signed-in Backstage user. Backstage checks the user's token; the handler
 * then signs an assertion naming the user, Weirkey, and this one method and path, and sends that
 * instead, so the user's Backstage token never reaches Weirkey.
 */
export function createWeirkeyHandler(options: WeirkeyHandlerOptions): Handler {
  const key =
    typeof options.privateKey === "string" ? createPrivateKey(options.privateKey) : options.privateKey;
  if (key.type !== "private" || key.asymmetricKeyType !== "ed25519") {
    throw new Error("weirkey.privateKey must be an Ed25519 private key");
  }
  const base = new URL(options.baseUrl).href.replace(/\/+$/, "");
  const doFetch = options.fetch ?? fetch;
  const timeoutMs = options.timeoutMs;

  return (req, res, next) => {
    const { pathname, search } = new URL(req.url, "http://localhost");
    if (!ROUTES.some(([method, path]) => method === req.method && path.test(pathname))) {
      return next();
    }
    (async () => {
      const credentials = await options.httpAuth.credentials(req, { allow: ["user"] });
      const body = req.method === "POST" ? await readBody(req) : undefined;
      if (body === null) return reply(res, 413, "request body too large");
      const headers: Record<string, string> = {
        Accept: "application/json",
        Authorization: `Bearer ${assertion(key, credentials.principal.userEntityRef, req.method, pathname)}`,
      };
      if (body) headers["Content-Type"] = "application/json";
      let resp: Response;
      try {
        resp = await doFetch(`${base}${pathname}${search}`, {
          method: req.method,
          headers,
          body: body || undefined,
          redirect: "manual",
          signal: timeoutMs === undefined ? undefined : AbortSignal.timeout(timeoutMs),
        });
      } catch {
        return reply(res, 502, "could not reach Weirkey");
      }
      if (resp.type === "opaqueredirect" || (resp.status >= 300 && resp.status < 400)) {
        return reply(res, 502, "Weirkey redirected the request; check weirkey.baseUrl");
      }
      res.statusCode = resp.status;
      res.setHeader("Content-Type", resp.headers.get("Content-Type") ?? "application/json");
      res.end(await resp.text());
    })().catch(next);
  };
}

function assertion(key: KeyObject, sub: string, method: string, path: string): string {
  const now = Math.floor(Date.now() / 1000);
  const head = b64({ alg: "EdDSA", typ: ASSERTION_TYPE });
  const claims = b64({
    iss: ASSERTION_ISSUER,
    aud: "weirkey",
    sub,
    htm: method,
    htu: path,
    iat: now,
    exp: now + ASSERTION_LIFETIME_SECONDS,
  });
  const sig = sign(null, Buffer.from(`${head}.${claims}`), key).toString("base64url");
  return `${head}.${claims}.${sig}`;
}

const b64 = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");

/** The JSON body to pass on, "" for none, or null when it is too large. */
async function readBody(req: Req): Promise<string | null> {
  // A body parser in front of the plugin may have read the body already.
  if (typeof req.body === "string" || Buffer.isBuffer(req.body)) {
    return req.body.length > MAX_BODY_BYTES ? null : req.body.toString();
  }
  if (req.body !== undefined) {
    return Object.keys(req.body ?? {}).length ? JSON.stringify(req.body) : "";
  }
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req as IncomingMessage) {
    size += (chunk as Buffer).length;
    if (size > MAX_BODY_BYTES) return null;
    chunks.push(chunk as Buffer);
  }
  return Buffer.concat(chunks).toString();
}

function reply(res: Parameters<Handler>[1], status: number, detail: string): void {
  res.statusCode = status;
  res.setHeader("Content-Type", "application/json");
  res.end(JSON.stringify({ detail }));
}
