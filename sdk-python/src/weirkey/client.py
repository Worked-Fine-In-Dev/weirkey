"""Python client for the Weirkey API.

from weirkey import Client

wk = Client()  # WEIRKEY_API_URL and WEIRKEY_TOKEN (or WEIRKEY_TOKEN_SECRET) from the environment
req = wk.request("restart the payments pods in staging", wait=True)
if req["status"] == "approved":
    kubeconfig = wk.credentials(req["id"])["kubeconfig"]
"""

import hashlib
import json
import os
import secrets
import time
from collections.abc import Callable, Generator
from typing import Any, Literal, Self
from urllib.parse import quote, urlsplit

import httpx

Request = dict[str, Any]
"""A request as the API returns it: `id`, `status`, `scope`, `decisions`, `approvals`, ..."""

DEFAULT_URL = "http://localhost:8000"
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})

# A request in one of these states is waiting on someone else's decision.
WAITING = frozenset({"scoped", "pending_approval"})


def _seg(value: str) -> str:
    """One URL path segment, so an id like "x/execute" can't reach another endpoint."""
    return quote(value, safe="")


class Unset:
    """Type of UNSET, the default meaning "leave this field unchanged"."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = Unset()


class WeirkeyError(Exception):
    """The API rejected a call, or could not be reached (`status_code` is None)."""

    def __init__(self, message: str, status_code: int | None = None, detail: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


def is_safe_url(url: str) -> bool:
    """True for https://, or http:// to this machine: the only URLs a token may be sent to."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)


def unsafe_url_message(url: str) -> str:
    return (
        f"refusing to send your Weirkey token to {url}: "
        "WEIRKEY_API_URL must be https://, or http:// to localhost"
    )


def scope(
    action: str,
    resources: list[str],
    duration_seconds: int = 3600,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an explicit scope, e.g. `scope("kubernetes.scale", ["deployment/web"])`."""
    return {
        "action": action,
        "resources": resources,
        "duration_seconds": duration_seconds,
        "params": params or {},
    }


def new_token() -> tuple[str, str]:
    """A new API token and its SHA-256, for an admin to enroll (``add_actor(token_sha256=)``)."""
    token = "wk_" + secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()


def scope_differs(req: Request, system: str | None, wanted: dict[str, Any]) -> bool:
    """Whether a request's system, action, resources or params differ from `wanted`.

    A pipeline that makes the change itself must check this before relying on an approval.
    """
    got = req.get("scope") or {}
    return (
        req.get("system_id") != system
        or got.get("action") != wanted["action"]
        or sorted(got.get("resources") or []) != sorted(wanted["resources"])
        or (got.get("params") or {}) != (wanted.get("params") or {})
    )


class _Bearer(httpx.Auth):
    def __init__(self, token: str | Callable[[], str]):
        self._token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        token = self._token() if callable(self._token) else self._token
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


class Client:
    """Talks to a Weirkey server. Use as a context manager, or call `close()`.

    `token` is an API token, or a function returning a fresh token for each call. Only the CLI
    uses the sign-in saved by `weirkey login`, so agents and scripts run by a signed-in person
    never act as that person without an explicit WEIRKEY_TOKEN.
    """

    def __init__(
        self,
        url: str | None = None,
        token: str | Callable[[], str] | None = None,
        *,
        timeout: float = 60,
        http: httpx.Client | None = None,
    ):
        if http is None:
            url = url or os.environ.get("WEIRKEY_API_URL", DEFAULT_URL)
            if not is_safe_url(url):
                raise WeirkeyError(unsafe_url_message(url))
            token = token or os.environ.get("WEIRKEY_TOKEN")
            if not token and (ref := os.environ.get("WEIRKEY_TOKEN_SECRET")):
                from weirkey.secrets import read_secret

                token = read_secret(ref).strip()
            if not token:
                raise WeirkeyError(
                    "set WEIRKEY_TOKEN to your Weirkey API token, "
                    "or WEIRKEY_TOKEN_SECRET to the cloud secret that holds it"
                )
            http = httpx.Client(base_url=url, auth=_Bearer(token), timeout=timeout)
        self._http = http

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise WeirkeyError(f"could not reach Weirkey: {exc}") from exc
        if not resp.is_success:
            if resp.is_redirect:
                location = resp.headers.get("location")
                raise WeirkeyError(
                    f"{resp.status_code}: redirected to {location}; check WEIRKEY_API_URL",
                    resp.status_code,
                )
            try:
                detail = resp.json().get("detail", resp.text)
            except (ValueError, AttributeError):
                detail = resp.text
            text = detail if isinstance(detail, str) else json.dumps(detail)
            raise WeirkeyError(f"{resp.status_code}: {text}", resp.status_code, detail)
        return resp.json()

    # Requests

    def request(
        self,
        text: str | None = None,
        *,
        system: str | None = None,
        scope: dict[str, Any] | None = None,
        justification: str | None = None,
        on_behalf_of: str | None = None,
        wait: bool = False,
        timeout: float | None = None,
        poll_interval: float = 2,
    ) -> Request:
        """Ask for access in plain language, or with an explicit `scope` and `system`.

        Policy decides at once: the returned `status` is `approved`, `denied`,
        `pending_approval`, or `submitted` (no scope could be proposed; set one with
        `set_scope`). With `wait=True`, waits for a pending request to be decided.
        """
        body: dict[str, Any] = {
            "text": text,
            "justification": justification,
            "system_id": system,
            "scope": scope,
            "on_behalf_of_id": on_behalf_of,
        }
        req: Request = self._call("POST", "/v1/requests", json=body)
        if wait:
            req = self.wait(req["id"], timeout=timeout, poll_interval=poll_interval, current=req)
        return req

    def wait(
        self,
        request_id: str,
        *,
        timeout: float | None = None,
        poll_interval: float = 2,
        current: Request | None = None,
    ) -> Request:
        """Poll until the request leaves `pending_approval`. Raises TimeoutError."""
        deadline = None if timeout is None else time.monotonic() + timeout
        req = current or self.get(request_id)
        while req["status"] in WAITING:
            pause = poll_interval
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"request {request_id} is still {req['status']}")
                pause = min(pause, remaining)
            time.sleep(pause)
            req = self.get(request_id)
        return req

    def get(self, request_id: str) -> Request:
        result: Request = self._call("GET", f"/v1/requests/{_seg(request_id)}")
        return result

    def list_requests(
        self, status: str | None = None, limit: int = 100, *, mine: bool = False
    ) -> list[Request]:
        params: dict[str, Any] = {"limit": limit}
        if mine:
            params["mine"] = True
        if status:
            params["status"] = status
        result: list[Request] = self._call("GET", "/v1/requests", params=params)
        return result

    def set_scope(self, request_id: str, system: str, scope: dict[str, Any]) -> Request:
        """Scope a request Weirkey could not scope by itself; policy then decides."""
        body = {"system_id": system, "scope": scope}
        result: Request = self._call("POST", f"/v1/requests/{_seg(request_id)}/scope", json=body)
        return result

    def decide(
        self, request_id: str, verdict: Literal["approve", "deny"], comment: str | None = None
    ) -> Request:
        body = {"verdict": verdict, "comment": comment}
        result: Request = self._call(
            "POST", f"/v1/requests/{_seg(request_id)}/approvals", json=body
        )
        return result

    def approve(self, request_id: str, comment: str | None = None) -> Request:
        return self.decide(request_id, "approve", comment)

    def deny(self, request_id: str, comment: str | None = None) -> Request:
        return self.decide(request_id, "deny", comment)

    def cancel(self, request_id: str) -> Request:
        """Cancel your request; live access is revoked."""
        result: Request = self._call("POST", f"/v1/requests/{_seg(request_id)}/cancel")
        return result

    def execute(self, request_id: str) -> Request:
        """Have Weirkey make the approved change itself (restart, scale); no credentials."""
        # The reply comes once the change is made, which can take minutes (a cloud resource).
        t = self._http.timeout
        wait = httpx.Timeout(connect=t.connect, read=None, write=t.write, pool=t.pool)
        path = f"/v1/requests/{_seg(request_id)}/execute"
        result: Request = self._call("POST", path, extensions={"timeout": wait.as_dict()})
        return result

    def credentials(self, request_id: str) -> dict[str, Any]:
        """Collect the short-lived credential for an approved request. Works only once."""
        result: dict[str, Any] = self._call("POST", f"/v1/requests/{_seg(request_id)}/credentials")
        return result

    # Evidence

    def evidence(
        self, request_id: str | None = None, after_seq: int = 0, limit: int = 200
    ) -> list[dict[str, Any]]:
        """Read evidence events in order. Without `request_id` this needs admin."""
        params: dict[str, Any] = {"after_seq": after_seq, "limit": limit}
        if request_id:
            params["request_id"] = request_id
        result: list[dict[str, Any]] = self._call("GET", "/v1/evidence", params=params)
        return result

    def verify(self) -> dict[str, Any]:
        """Verify the evidence hash chain (admin)."""
        result: dict[str, Any] = self._call("GET", "/v1/evidence/verify")
        return result

    # Actors and systems

    def whoami(self) -> dict[str, Any]:
        result: dict[str, Any] = self._call("GET", "/v1/actors/me")
        return result

    def actors(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._call("GET", "/v1/actors")
        return result

    def add_actor(
        self,
        name: str,
        kind: Literal["human", "agent"] = "human",
        *,
        owner: str | None = None,
        external_id: str | None = None,
        admin: bool = False,
        approver: bool = False,
        token_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Create an actor (admin). The response's `token` is shown only once.

        With `token_sha256` (from `new_token()`, run by the human it's for) the server enrolls
        that token instead of minting one, and `token` is None. The server must allow it.
        """
        body: dict[str, Any] = {
            "name": name,
            "kind": kind,
            "owner_id": owner,
            "external_id": external_id,
            "is_admin": admin,
            "is_approver": approver,
        }
        if token_sha256 is not None:
            body["token_sha256"] = token_sha256
        result: dict[str, Any] = self._call("POST", "/v1/actors", json=body)
        if token_sha256 is not None and result.get("token") is not None:
            raise WeirkeyError(
                f"the server minted a token for {name} instead of enrolling yours: it doesn't "
                f"support enrollment, so disable actor {result.get('id')} and upgrade it"
            )
        return result

    def update_actor(
        self,
        actor_id: str,
        *,
        external_id: str | None | Unset = UNSET,
        owner: str | None | Unset = UNSET,
        approver: bool | None = None,
        disabled: bool | None = None,
    ) -> dict[str, Any]:
        """Change an actor (admin). Only the arguments you pass are changed.

        Pass ``external_id=None`` to unlink the actor's identity, or ``owner=None`` to make an
        agent org-owned (not tied to an individual human).
        """
        body: dict[str, Any] = {}
        if not isinstance(external_id, Unset):
            body["external_id"] = external_id
        if not isinstance(owner, Unset):
            body["owner_id"] = owner
        if approver is not None:
            body["is_approver"] = approver
        if disabled is not None:
            body["disabled"] = disabled
        result: dict[str, Any] = self._call("PATCH", f"/v1/actors/{_seg(actor_id)}", json=body)
        return result

    def revoke_tokens(self, actor_id: str) -> int:
        """Revoke every API token an actor holds (admin). Returns how many were revoked."""
        result: dict[str, Any] = self._call("DELETE", f"/v1/actors/{_seg(actor_id)}/tokens")
        return int(result["revoked"])

    def issue_token(self, actor_id: str, *, expires_in_days: int | None = None) -> dict[str, Any]:
        """Issue another API token for an actor (admin): `token` and `expires_at`.

        Without `expires_in_days` it lasts the server's default lifetime.
        """
        body = {"expires_in_days": expires_in_days}
        result: dict[str, Any] = self._call(
            "POST", f"/v1/actors/{_seg(actor_id)}/tokens", json=body
        )
        return result

    def tokens(self, actor_id: str | None = None) -> list[dict[str, Any]]:
        """Metadata of an actor's API tokens (admin), or of yours without `actor_id`.

        Shows when each expires and was last used; never the token itself.
        """
        path = f"/v1/actors/{_seg(actor_id)}/tokens" if actor_id else "/v1/actors/me/tokens"
        result: list[dict[str, Any]] = self._call("GET", path)
        return result

    def rotate_token(self, *, expires_in_days: int | None = None) -> str:
        """Revoke all your tokens and return a new one only you have seen."""
        body = {"expires_in_days": expires_in_days}
        result: dict[str, Any] = self._call("POST", "/v1/actors/me/tokens", json=body)
        return str(result["token"])

    def systems(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = self._call("GET", "/v1/systems")
        return result

    def add_system(
        self, name: str, kind: str, environment: str, config: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Register a target system (admin)."""
        body: dict[str, Any] = {"name": name, "kind": kind, "environment": environment}
        if config is not None:
            body["config"] = config
        result: dict[str, Any] = self._call("POST", "/v1/systems", json=body)
        return result
