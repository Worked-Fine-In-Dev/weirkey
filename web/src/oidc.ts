/**
 * Browser sign-in with the authorization code flow and PKCE (RFC 7636). The page gets an ID
 * token issued to Weirkey's client ID and sends it to Weirkey, which verifies its signature.
 */

export interface Discovery {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  scopes_supported?: string[];
  code_challenge_methods_supported?: string[];
}

/** What the page keeps while the person is at the provider. */
export interface Pending {
  issuer: string;
  client_id: string;
  redirect_uri: string;
  token_endpoint: string;
  state: string;
  nonce: string;
  verifier: string;
}

// No offline_access: the page keeps no refresh token, and signs in again when the token expires.
const OPTIONAL_SCOPES = ["email", "profile"];

export function base64url(bytes: Uint8Array): string {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export function randomString(): string {
  return base64url(crypto.getRandomValues(new Uint8Array(32)));
}

export async function codeChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64url(new Uint8Array(digest));
}

function https(value: unknown): value is string {
  return typeof value === "string" && value.startsWith("https://");
}

export async function discover(issuer: string, fetchFn: typeof fetch = fetch): Promise<Discovery> {
  const url = `${issuer.replace(/\/$/, "")}/.well-known/openid-configuration`;
  const resp = await fetchFn(url, { credentials: "omit", redirect: "error" });
  if (!resp.ok) throw new Error(`could not read ${url} (HTTP ${resp.status})`);
  const doc = (await resp.json()) as Partial<Discovery>;
  if (doc.issuer !== issuer) throw new Error(`${url} names a different issuer`);
  if (!https(doc.authorization_endpoint) || !https(doc.token_endpoint)) {
    throw new Error(`${url} has no https:// authorization and token endpoints`);
  }
  const methods = doc.code_challenge_methods_supported;
  if (methods && !methods.includes("S256")) throw new Error(`${issuer} doesn't support PKCE`);
  return doc as Discovery;
}

export function authorizeUrl(doc: Discovery, pending: Pending, challenge: string): string {
  const supported = new Set(doc.scopes_supported ?? []);
  const scope = ["openid", ...OPTIONAL_SCOPES.filter((s) => supported.has(s))].join(" ");
  const url = new URL(doc.authorization_endpoint);
  url.searchParams.set("response_type", "code");
  url.searchParams.set("client_id", pending.client_id);
  url.searchParams.set("redirect_uri", pending.redirect_uri);
  url.searchParams.set("scope", scope);
  url.searchParams.set("state", pending.state);
  url.searchParams.set("nonce", pending.nonce);
  url.searchParams.set("code_challenge", challenge);
  url.searchParams.set("code_challenge_method", "S256");
  return url.href;
}

/** The ID token's claims, unverified: Weirkey checks the signature on every call. */
export function claims(idToken: string): Record<string, unknown> {
  const part = idToken.split(".")[1];
  if (!part) throw new Error("not an ID token");
  const binary = atob(part.replace(/-/g, "+").replace(/_/g, "/"));
  const json = new TextDecoder().decode(Uint8Array.from(binary, (c) => c.charCodeAt(0)));
  return JSON.parse(json) as Record<string, unknown>;
}

/** Why the page shouldn't use this ID token, or null if it's the one it asked for. */
export function idTokenProblem(idToken: string, pending: Pending, now: number): string | null {
  let c: Record<string, unknown>;
  try {
    c = claims(idToken);
  } catch {
    return "the provider returned an unreadable ID token";
  }
  const aud = c.aud;
  if (c.iss !== pending.issuer) return "the ID token is from a different issuer";
  if (!(aud === pending.client_id || (Array.isArray(aud) && aud.includes(pending.client_id)))) {
    return "the ID token is for a different client";
  }
  // A token from another sign-in, e.g. one an attacker started, doesn't carry our nonce.
  if (c.nonce !== pending.nonce) return "the ID token is from a different sign-in";
  if (typeof c.exp !== "number" || c.exp <= now) return "the ID token has expired";
  return null;
}

/** When the token expires, in seconds since the epoch, or 0 if it doesn't say. */
export function expiry(idToken: string): number {
  try {
    const exp = claims(idToken).exp;
    return typeof exp === "number" ? exp : 0;
  } catch {
    return 0;
  }
}

export async function exchange(
  pending: Pending,
  code: string,
  fetchFn: typeof fetch = fetch,
): Promise<string> {
  const resp = await fetchFn(pending.token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      code,
      redirect_uri: pending.redirect_uri,
      client_id: pending.client_id,
      code_verifier: pending.verifier,
    }),
    credentials: "omit",
    redirect: "error",
  });
  const body = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
  if (!resp.ok) {
    const why = body.error_description ?? body.error;
    throw new Error(typeof why === "string" ? why : `token request failed (HTTP ${resp.status})`);
  }
  if (typeof body.id_token !== "string") {
    throw new Error("the provider returned no ID token; is the openid scope allowed?");
  }
  const problem = idTokenProblem(body.id_token, pending, Date.now() / 1000);
  if (problem) throw new Error(problem);
  return body.id_token;
}

// Fixed text per error code (RFC 6749 section 4.1.2.1, OpenID Connect Core section 3.1.2.6).
// The provider's error_description isn't shown: anyone can put one in a link to this page.
const CALLBACK_ERRORS: Record<string, string> = {
  access_denied: "the sign-in was cancelled or denied",
  login_required: "you need to sign in at your identity provider first",
  interaction_required: "your identity provider needs you to finish signing in there",
  consent_required: "your identity provider needs your consent for Weirkey",
  account_selection_required: "choose an account at your identity provider",
  invalid_scope: "your identity provider refused the requested scopes",
  unauthorized_client: "your identity provider doesn't allow Weirkey's client this sign-in",
  temporarily_unavailable: "your identity provider is temporarily unavailable; try again",
  server_error: "your identity provider had an error; try again",
};

/** What the page shows for an error the provider returned to the redirect URI. */
export function callbackError(code: string): string {
  return `sign-in failed: ${CALLBACK_ERRORS[code] ?? "your identity provider returned an error"}`;
}

/**
 * Finishes the sign-in this tab started, from the parameters the provider sent back.
 * Returns the ID token, or null for a response to no sign-in started here: anyone can link to
 * the page with made-up parameters, so those are ignored and leave a pending sign-in in place.
 */
export async function finishSignIn(
  params: URLSearchParams,
  storage: Pick<Storage, "getItem" | "removeItem">,
  key: string,
  fetchFn: typeof fetch = fetch,
): Promise<string | null> {
  let pending: Pending | null = null;
  try {
    pending = JSON.parse(storage.getItem(key) ?? "null") as Pending | null;
  } catch {
    // Unreadable: treat as no sign-in started.
  }
  const state = params.get("state");
  // The state ties the response to the sign-in this tab started (CSRF protection).
  if (!pending || typeof pending.state !== "string" || !state || state !== pending.state) {
    return null;
  }
  storage.removeItem(key);
  const error = params.get("error");
  if (error) throw new Error(callbackError(error));
  const code = params.get("code");
  if (!code) throw new Error("the identity provider sent no sign-in code; sign in again");
  return exchange(pending, code, fetchFn);
}
