import {
  Api,
  ApiError,
  oidcConfig,
  type Actor,
  type EvidenceEvent,
  type OidcConfig,
  type System,
  type WeirkeyRequest,
} from "./api.ts";
import {
  actorLabel,
  canCancel,
  canDecide,
  canExecute,
  describeScope,
  policyReasons,
  statusLabel,
} from "./logic.ts";
import * as oidc from "./oidc.ts";

// The UI is at <server>/ui/, so this is the server's URL, also behind a path prefix.
const BASE = new URL("..", location.href).href;
// Kept for this tab only, and sent only to this server: deployments behind different path
// prefixes of one origin share sessionStorage, so the keys name the server.
const TOKEN_KEY = `weirkey.token:${BASE}`;
const PENDING_KEY = `weirkey.signin:${BASE}`;
const root = document.getElementById("app") as HTMLElement;

interface Saved {
  kind: "oidc" | "token";
  value: string;
}

type Child = Node | string | null | undefined | false;

/** An element. Strings become text, never HTML, so request text can't inject markup. */
function h<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attrs: Record<string, string | boolean> = {},
  ...children: Child[]
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === true) el.setAttribute(name, "");
    else if (value !== false) el.setAttribute(name, value);
  }
  for (const child of children) if (child) el.append(child);
  return el;
}

function fill(parent: HTMLElement, ...children: Child[]): void {
  parent.replaceChildren(...children.filter((c): c is Node | string => Boolean(c)));
}

function button(label: string, onClick: () => Promise<void> | void, cls = ""): HTMLButtonElement {
  const b = h("button", { type: "button", class: cls }, label);
  b.addEventListener("click", async () => {
    b.disabled = true;
    try {
      await onClick();
    } finally {
      b.disabled = false;
    }
  });
  return b;
}

function message(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

// Why intake couldn't scope the request, so the requester knows what to add.
function unscopedReason(e: EvidenceEvent): string {
  const reason = e.event_type === "ai.unscoped" ? e.payload.reason : undefined;
  return typeof reason === "string" ? `: ${reason}` : "";
}

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

function saved(): Saved | null {
  try {
    const s = JSON.parse(sessionStorage.getItem(TOKEN_KEY) ?? "null") as Saved | null;
    if (s && (s.kind !== "oidc" || oidc.expiry(s.value) > Date.now() / 1000 + 30)) return s;
  } catch {
    // Unreadable: sign in again.
  }
  sessionStorage.removeItem(TOKEN_KEY);
  return null;
}

function save(s: Saved): void {
  sessionStorage.setItem(TOKEN_KEY, JSON.stringify(s));
}

function signOut(): void {
  sessionStorage.removeItem(TOKEN_KEY);
}

function redirectUri(): string {
  return `${location.origin}${location.pathname}`;
}

async function beginSignIn(config: OidcConfig): Promise<void> {
  const doc = await oidc.discover(config.issuer);
  const pending: oidc.Pending = {
    issuer: config.issuer,
    client_id: config.client_id,
    redirect_uri: redirectUri(),
    token_endpoint: doc.token_endpoint,
    state: oidc.randomString(),
    nonce: oidc.randomString(),
    verifier: oidc.randomString(),
  };
  sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending));
  location.assign(oidc.authorizeUrl(doc, pending, await oidc.codeChallenge(pending.verifier)));
}

async function finishSignIn(params: URLSearchParams): Promise<void> {
  const raw = sessionStorage.getItem(PENDING_KEY);
  sessionStorage.removeItem(PENDING_KEY);
  const error = params.get("error");
  if (error) throw new Error(`sign-in failed: ${params.get("error_description") ?? error}`);
  const pending = raw ? (JSON.parse(raw) as oidc.Pending) : null;
  const code = params.get("code");
  // The state ties the response to the sign-in this tab started (CSRF protection).
  if (!pending || !code || params.get("state") !== pending.state) {
    throw new Error("that sign-in wasn't started here; sign in again");
  }
  save({ kind: "oidc", value: await oidc.exchange(pending, code) });
}

async function showSignIn(notice: string | null): Promise<void> {
  let config: OidcConfig | null = null;
  let problem = notice;
  try {
    config = await oidcConfig(BASE);
  } catch (err) {
    problem = `Could not reach Weirkey: ${message(err)}`;
  }
  const tokenInput = h("input", {
    type: "password",
    name: "token",
    autocomplete: "off",
    required: true,
    placeholder: "wk_…",
  });
  const form = h(
    "form",
    { class: "stack" },
    h("label", {}, config ? "Or use an API token" : "API token", tokenInput),
    h("button", { type: "submit", class: config ? "" : "primary" }, "Sign in with token"),
  );
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    save({ kind: "token", value: tokenInput.value.trim() });
    void start(null);
  });
  const signInError = h("p", { class: "error", role: "alert", hidden: !problem }, problem);
  root.replaceChildren(
    h(
      "section",
      { class: "card narrow" },
      h("h1", {}, "Sign in to Weirkey"),
      signInError,
      config &&
        button(
          `Sign in with ${new URL(config.issuer).host}`,
          async () => {
            try {
              await beginSignIn(config);
            } catch (err) {
              signInError.textContent = message(err);
              signInError.hidden = false;
            }
          },
          "primary",
        ),
      form,
    ),
  );
}

interface Context {
  api: Api;
  me: Actor;
  names: Map<string, string>;
  systems: Map<string, System>;
  banner: HTMLElement;
  pending: HTMLElement;
  mine: HTMLElement;
  detail: HTMLElement;
}

function show(ctx: Context, err: unknown): void {
  if (err instanceof ApiError && err.status === 401) {
    signOut();
    void showSignIn("Your sign-in has expired. Sign in again.");
    return;
  }
  ctx.banner.textContent = message(err);
  ctx.banner.hidden = false;
}

/** Runs an action, then reloads the lists; errors show in the banner. */
async function act(ctx: Context, action: () => Promise<unknown>): Promise<void> {
  ctx.banner.hidden = true;
  try {
    await action();
    await reload(ctx);
  } catch (err) {
    show(ctx, err);
  }
}

function systemName(ctx: Context, id: string | null): string {
  if (id === null) return "no system yet";
  return ctx.systems.get(id)?.name ?? id.slice(0, 8);
}

function summary(ctx: Context, req: WeirkeyRequest): HTMLElement {
  return h(
    "div",
    { class: "summary" },
    h("span", { class: `status ${req.status}` }, statusLabel(req.status)),
    h("strong", {}, req.raw_text ?? describeScope(req)),
    h(
      "span",
      { class: "muted" },
      `${describeScope(req)} · ${systemName(ctx, req.system_id)} · asked by ` +
        `${actorLabel(req.requester_id, ctx.me, ctx.names)} · ${when(req.created_at)}`,
    ),
  );
}

function pendingItem(ctx: Context, req: WeirkeyRequest): HTMLElement {
  const comment = h("input", { type: "text", maxlength: "4000", placeholder: "Comment (optional)" });
  const decide = (verdict: "approve" | "deny") => () =>
    act(ctx, () => ctx.api.decide(req.id, verdict, comment.value.trim() || null));
  const reasons = policyReasons(req);
  return h(
    "li",
    { class: "item" },
    summary(ctx, req),
    req.justification && h("p", {}, `Why: ${req.justification}`),
    reasons.length > 0 && h("ul", { class: "reasons" }, ...reasons.map((r) => h("li", {}, r))),
    h(
      "div",
      { class: "actions" },
      comment,
      button("Approve", decide("approve"), "primary"),
      button("Deny", decide("deny"), "danger"),
      button("Details", () => showDetail(ctx, req.id)),
    ),
  );
}

function mineItem(ctx: Context, req: WeirkeyRequest): HTMLElement {
  return h(
    "li",
    { class: "item" },
    summary(ctx, req),
    h(
      "div",
      { class: "actions" },
      canExecute(req, ctx.me) &&
        button("Run it", () => act(ctx, () => ctx.api.execute(req.id)), "primary"),
      canCancel(req, ctx.me) &&
        button("Cancel", () => act(ctx, () => ctx.api.cancel(req.id)), "danger"),
      button("Details", () => showDetail(ctx, req.id)),
    ),
  );
}

function list(items: HTMLElement[], empty: string): HTMLElement {
  return items.length ? h("ul", { class: "items" }, ...items) : h("p", { class: "muted" }, empty);
}

async function reload(ctx: Context): Promise<void> {
  const [pending, mine] = await Promise.all([
    ctx.me.is_approver || ctx.me.is_admin
      ? ctx.api.requests({ status: "pending_approval" })
      : Promise.resolve([]),
    ctx.api.requests({ mine: true }),
  ]);
  ctx.pending.replaceChildren(
    list(
      pending.filter((r) => canDecide(r, ctx.me)).map((r) => pendingItem(ctx, r)),
      "Nothing needs your approval.",
    ),
  );
  ctx.mine.replaceChildren(
    list(
      mine.map((r) => mineItem(ctx, r)),
      "You haven't asked for anything yet.",
    ),
  );
}

function row(label: string, value: Child): HTMLElement {
  return h("div", { class: "row" }, h("dt", {}, label), h("dd", {}, value));
}

async function showDetail(ctx: Context, id: string): Promise<void> {
  ctx.banner.hidden = true;
  let req: WeirkeyRequest;
  let events: Awaited<ReturnType<Api["evidence"]>>;
  try {
    [req, events] = await Promise.all([ctx.api.get(id), ctx.api.evidence(id)]);
  } catch (err) {
    show(ctx, err);
    return;
  }
  const who = (actorId: string | null) => actorLabel(actorId, ctx.me, ctx.names);
  ctx.detail.replaceChildren(
    h(
      "section",
      { class: "card" },
      h(
        "div",
        { class: "heading" },
        h("h2", {}, "Request"),
        button("Close", () => ctx.detail.replaceChildren()),
      ),
      h(
        "dl",
        {},
        row("ID", h("code", {}, req.id)),
        row("Status", statusLabel(req.status)),
        row("Asked", req.raw_text ?? "—"),
        row("Why", req.justification ?? "—"),
        row("System", systemName(ctx, req.system_id)),
        row("Scope", describeScope(req)),
        row("Asked by", who(req.requester_id)),
        req.on_behalf_of_id && row("On behalf of", who(req.on_behalf_of_id)),
        row("Access expires", when(req.expires_at)),
      ),
      h("h3", {}, "Policy"),
      list(
        req.decisions.map((d) =>
          h("li", {}, `${d.outcome}: ${d.reasons.join("; ") || "no reasons given"}`),
        ),
        "No policy decision yet.",
      ),
      h("h3", {}, "Approvals"),
      list(
        req.approvals.map((a) =>
          h(
            "li",
            {},
            `${who(a.approver_id)}: ${a.verdict}${a.comment ? ` — “${a.comment}”` : ""} · ${when(a.created_at)}`,
          ),
        ),
        "No approvals yet.",
      ),
      req.execution && h("h3", {}, "Execution"),
      req.execution && h("pre", {}, JSON.stringify(req.execution, null, 2)),
      h("h3", {}, "Evidence"),
      list(
        events.map((e) =>
          h(
            "li",
            {},
            `#${e.seq} ${e.event_type}${unscopedReason(e)} · ${who(e.actor_id)} · ${when(e.created_at)}`,
          ),
        ),
        "No evidence recorded.",
      ),
    ),
  );
  ctx.detail.scrollIntoView({ behavior: "smooth", block: "start" });
}

function askForm(ctx: Context): HTMLElement {
  const text = h("textarea", {
    name: "text",
    rows: "2",
    maxlength: "4000",
    required: true,
    placeholder: "e.g. restart the checkout deployment in staging",
  });
  const system = h(
    "select",
    { name: "system" },
    h("option", { value: "" }, "Let Weirkey work it out"),
    ...[...ctx.systems.values()].map((s) =>
      h("option", { value: s.id }, `${s.name} (${s.kind}, ${s.environment})`),
    ),
  );
  const why = h("input", { type: "text", name: "justification", maxlength: "4000" });
  const submit = h("button", { type: "submit", class: "primary" }, "Ask");
  const form = h(
    "form",
    { class: "card stack" },
    h("h2", {}, "Ask for access"),
    h("label", {}, "What do you need?", text),
    h("div", { class: "pair" }, h("label", {}, "System", system), h("label", {}, "Why?", why)),
    submit,
  );
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    submit.disabled = true;
    await act(ctx, async () => {
      const req = await ctx.api.ask({
        text: text.value.trim(),
        system_id: system.value || null,
        justification: why.value.trim() || null,
      });
      form.reset();
      await showDetail(ctx, req.id);
    });
    submit.disabled = false;
  });
  return form;
}

async function showMain(api: Api, me: Actor): Promise<void> {
  const [systems, actors] = await Promise.all([
    api.systems(),
    me.is_admin ? api.actors() : Promise.resolve([]),
  ]);
  const ctx: Context = {
    api,
    me,
    names: new Map(actors.map((a) => [a.id, a.name])),
    systems: new Map(systems.map((s) => [s.id, s])),
    banner: h("p", { class: "error", role: "alert", hidden: true }),
    pending: h("div"),
    mine: h("div"),
    detail: h("div"),
  };
  const verifyResult = h("span", { class: "muted" });
  const roles = [me.is_admin && "admin", me.is_approver && "approver"].filter(Boolean).join(", ");
  fill(
    root,
    h(
      "header",
      {},
      h("h1", {}, "Weirkey"),
      h("span", { class: "muted" }, roles ? `${me.name} (${roles})` : me.name),
      button("Refresh", () => act(ctx, async () => {})),
      button("Sign out", () => {
        signOut();
        void showSignIn(null);
      }),
    ),
    ctx.banner,
    askForm(ctx),
    (me.is_approver || me.is_admin) &&
      h("section", { class: "card" }, h("h2", {}, "Waiting for your approval"), ctx.pending),
    h("section", { class: "card" }, h("h2", {}, "Your requests"), ctx.mine),
    ctx.detail,
    me.is_admin &&
      h(
        "section",
        { class: "card" },
        h("h2", {}, "Evidence log"),
        h(
          "div",
          { class: "actions" },
          button("Verify the chain", async () => {
            try {
              const v = await api.verify();
              verifyResult.textContent = v.valid
                ? `Intact: ${v.events_checked} events checked${v.keyed ? "" : " (unkeyed)"}.`
                : `Broken at event #${v.first_invalid_seq}: ${v.error ?? "hash mismatch"}`;
            } catch (err) {
              show(ctx, err);
            }
          }),
          verifyResult,
        ),
      ),
  );
  await reload(ctx);
}

async function start(notice: string | null): Promise<void> {
  const s = saved();
  if (!s) return showSignIn(notice);
  const api = new Api(BASE, s.value);
  try {
    await showMain(api, await api.me());
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) {
      signOut();
      return showSignIn(
        s.kind === "oidc"
          ? "You signed in, but no Weirkey actor is linked to you. Ask an admin to link you."
          : "That token isn't valid, or has expired or been revoked.",
      );
    }
    root.replaceChildren(h("p", { class: "error", role: "alert" }, message(err)));
  }
}

async function boot(): Promise<void> {
  // https://, or http://localhost. Elsewhere tokens would cross the network in plain text.
  if (!window.isSecureContext) {
    root.replaceChildren(
      h("p", { class: "error", role: "alert" }, "Open Weirkey over https:// to sign in."),
    );
    return;
  }
  const params = new URLSearchParams(location.search);
  let notice: string | null = null;
  if (params.has("code") || params.has("error")) {
    // Drop the code from the address bar and history before anything else runs.
    history.replaceState(null, "", location.pathname);
    try {
      await finishSignIn(params);
    } catch (err) {
      notice = message(err);
    }
  }
  await start(notice);
}

void boot();
