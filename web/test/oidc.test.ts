import assert from "node:assert/strict";
import { test } from "node:test";

import {
  authorizeUrl,
  base64url,
  codeChallenge,
  discover,
  exchange,
  expiry,
  idTokenProblem,
  type Discovery,
  type Pending,
} from "../src/oidc.ts";

const ISSUER = "https://acme.okta.com/oauth2/default";
const DOC: Discovery = {
  issuer: ISSUER,
  authorization_endpoint: `${ISSUER}/v1/authorize`,
  token_endpoint: `${ISSUER}/v1/token`,
  scopes_supported: ["openid", "email", "profile", "offline_access"],
};
const PENDING: Pending = {
  issuer: ISSUER,
  client_id: "0oa-weirkey",
  redirect_uri: "https://weirkey.example.com/ui/",
  token_endpoint: DOC.token_endpoint,
  state: "state-1",
  nonce: "nonce-1",
  verifier: "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk",
};

function jwt(claims: Record<string, unknown>): string {
  const part = (o: unknown) => base64url(new TextEncoder().encode(JSON.stringify(o)));
  return `${part({ alg: "RS256" })}.${part(claims)}.sig`;
}

const now = 1_800_000_000;
const good = { iss: ISSUER, aud: "0oa-weirkey", nonce: "nonce-1", exp: now + 3600, sub: "00u" };

function respond(status: number, body: unknown): typeof fetch {
  return async () => new Response(JSON.stringify(body), { status });
}

test("the code challenge is RFC 7636's S256 example", async () => {
  assert.equal(await codeChallenge(PENDING.verifier), "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
});

test("the authorize URL asks for a code with PKCE, state and nonce", () => {
  const url = new URL(authorizeUrl(DOC, PENDING, "challenge"));
  assert.equal(url.origin + url.pathname, DOC.authorization_endpoint);
  const p = url.searchParams;
  assert.equal(p.get("response_type"), "code");
  assert.equal(p.get("client_id"), "0oa-weirkey");
  assert.equal(p.get("redirect_uri"), PENDING.redirect_uri);
  assert.equal(p.get("scope"), "openid email profile");
  assert.equal(p.get("state"), "state-1");
  assert.equal(p.get("nonce"), "nonce-1");
  assert.equal(p.get("code_challenge"), "challenge");
  assert.equal(p.get("code_challenge_method"), "S256");
});

test("only scopes the provider lists are asked for", () => {
  const url = new URL(authorizeUrl({ ...DOC, scopes_supported: ["openid"] }, PENDING, "c"));
  assert.equal(url.searchParams.get("scope"), "openid");
});

test("discovery refuses another issuer, plain http endpoints and no S256", async () => {
  assert.deepEqual(await discover(ISSUER, respond(200, DOC)), DOC);
  const bad = [
    { ...DOC, issuer: "https://evil.example.com" },
    { ...DOC, token_endpoint: "http://acme.okta.com/token" },
    { ...DOC, code_challenge_methods_supported: ["plain"] },
  ];
  for (const doc of bad) await assert.rejects(discover(ISSUER, respond(200, doc)));
  await assert.rejects(discover(ISSUER, respond(404, {})), /HTTP 404/);
});

test("an ID token must match the issuer, client, nonce and be unexpired", () => {
  assert.equal(idTokenProblem(jwt(good), PENDING, now), null);
  assert.equal(idTokenProblem(jwt({ ...good, aud: ["x", "0oa-weirkey"] }), PENDING, now), null);
  assert.match(idTokenProblem(jwt({ ...good, iss: "https://x" }), PENDING, now)!, /issuer/);
  assert.match(idTokenProblem(jwt({ ...good, aud: "other" }), PENDING, now)!, /client/);
  assert.match(idTokenProblem(jwt({ ...good, nonce: "other" }), PENDING, now)!, /sign-in/);
  assert.match(idTokenProblem(jwt({ ...good, exp: now - 1 }), PENDING, now)!, /expired/);
  assert.match(idTokenProblem("garbage", PENDING, now)!, /unreadable/);
  assert.equal(expiry(jwt(good)), now + 3600);
  assert.equal(expiry("garbage"), 0);
});

test("the code exchange sends the verifier and returns the checked ID token", async () => {
  const token = jwt({ ...good, exp: Date.now() / 1000 + 3600 });
  let sent: URLSearchParams | undefined;
  const fetchFn: typeof fetch = async (url, init) => {
    assert.equal(String(url), PENDING.token_endpoint);
    sent = init?.body as URLSearchParams;
    return new Response(JSON.stringify({ id_token: token, access_token: "a" }));
  };
  assert.equal(await exchange(PENDING, "code-1", fetchFn), token);
  assert.equal(sent?.get("grant_type"), "authorization_code");
  assert.equal(sent?.get("code"), "code-1");
  assert.equal(sent?.get("code_verifier"), PENDING.verifier);
  assert.equal(sent?.get("redirect_uri"), PENDING.redirect_uri);
  assert.equal(sent?.has("client_secret"), false);
});

test("the code exchange reports provider errors and bad tokens", async () => {
  const denied = respond(400, { error: "invalid_grant", error_description: "code expired" });
  await assert.rejects(exchange(PENDING, "c", denied), /code expired/);
  await assert.rejects(exchange(PENDING, "c", respond(200, {})), /no ID token/);
  const replayed = jwt({ ...good, nonce: "other", exp: Date.now() / 1000 + 3600 });
  await assert.rejects(exchange(PENDING, "c", respond(200, { id_token: replayed })), /sign-in/);
});
