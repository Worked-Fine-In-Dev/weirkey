export class ApiError extends Error {
    status;
    constructor(message, status) {
        super(message);
        this.name = "ApiError";
        this.status = status;
    }
}
/** A readable message from a Weirkey error response. */
export function errorMessage(status, body) {
    const detail = body?.detail;
    if (typeof detail === "string")
        return detail;
    if (Array.isArray(detail)) {
        return detail
            .map((d) => (typeof d?.msg === "string" ? d.msg : JSON.stringify(d)))
            .join("; ");
    }
    return `request failed (HTTP ${status})`;
}
const seg = encodeURIComponent;
async function call(base, path, init) {
    const resp = await fetch(new URL(path, base), {
        ...init,
        credentials: "omit",
        cache: "no-store",
        redirect: "error",
    });
    const body = await resp.json().catch(() => null);
    if (!resp.ok)
        throw new ApiError(errorMessage(resp.status, body), resp.status);
    return body;
}
/** How people sign in. Needs no token. */
export async function oidcConfig(base) {
    const body = await call(base, "v1/auth/config", {});
    return body.oidc;
}
/** The Weirkey API, called as the person signed in. `base` is the server's URL. */
export class Api {
    #base;
    #token;
    constructor(base, token) {
        this.#base = base;
        this.#token = token;
    }
    me() {
        return this.#call("GET", "v1/actors/me");
    }
    actors() {
        return this.#call("GET", "v1/actors");
    }
    systems() {
        return this.#call("GET", "v1/systems");
    }
    requests(options = {}) {
        const query = new URLSearchParams();
        if (options.status)
            query.set("status", options.status);
        if (options.mine)
            query.set("mine", "true");
        query.set("limit", "500");
        return this.#call("GET", `v1/requests?${query}`);
    }
    get(id) {
        return this.#call("GET", `v1/requests/${seg(id)}`);
    }
    ask(input) {
        return this.#call("POST", "v1/requests", input);
    }
    decide(id, verdict, comment) {
        return this.#call("POST", `v1/requests/${seg(id)}/approvals`, { verdict, comment });
    }
    cancel(id) {
        return this.#call("POST", `v1/requests/${seg(id)}/cancel`);
    }
    execute(id) {
        return this.#call("POST", `v1/requests/${seg(id)}/execute`);
    }
    evidence(requestId) {
        return this.#call("GET", `v1/evidence?request_id=${seg(requestId)}&limit=1000`);
    }
    verify() {
        return this.#call("GET", "v1/evidence/verify");
    }
    #call(method, path, body) {
        const headers = {
            Accept: "application/json",
            Authorization: `Bearer ${this.#token}`,
        };
        if (body !== undefined)
            headers["Content-Type"] = "application/json";
        return call(this.#base, path, {
            method,
            headers,
            body: body === undefined ? null : JSON.stringify(body),
        });
    }
}
