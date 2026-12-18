"""The access tools Weirkey offers AI agents, shared by the MCP server and the LangChain tools.

Agents can request, wait, have Weirkey make an approved change, collect credentials and cancel.
They cannot approve: that needs a human, through Slack, the CLI or the API. Credentials are
written to a private file and never returned to the model.
"""

import inspect
import os
import tempfile
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, Union, get_args, get_origin

from weirkey.client import Client, Request, WeirkeyError

MAX_WAIT_SECONDS = 600
CLOSED = "This request is closed. Submit a new request if you still need access."
NEXT = {
    "submitted": (
        "Weirkey could not work out the scope from the text. Ask again naming the system, "
        "action and resource (for example 'restart deployment/payments in staging')."
    ),
    "scoped": "Waiting on policy. Call check_request with wait_seconds to wait.",
    "pending_approval": (
        "A human must approve this. Call check_request with wait_seconds to wait for them."
    ),
    "approved": (
        "For a restart or scale, call execute_change and Weirkey makes the change. For other "
        "access, call get_credentials, and cancel the request when done."
    ),
    "executing": (
        "Weirkey is making the change, or credentials were collected; if so, call "
        "cancel_request as soon as you are done."
    ),
    "denied": "Denied. Do not resubmit the same request; see reasons.",
    "completed": CLOSED,
    "failed": CLOSED,
    "expired": CLOSED,
    "cancelled": CLOSED,
}

INSTRUCTIONS = """\
Use Weirkey whenever you need access to infrastructure. Describe what you need in plain
language with request_access; policy then allows it, denies it, or sends it to a human for
approval. Ask for the narrowest access and shortest time that does the job, and cancel the
request as soon as you are finished. You cannot approve requests yourself.
"""


PARAMETERS = {
    "request": (
        "What you need, in plain language, e.g. "
        "'restart deployment/payments in staging for 30 minutes'."
    ),
    "system": "A system id from list_systems, if you know it.",
    "justification": "Why you need it.",
    "wait_seconds": "Seconds (up to 600) to wait for a human to approve or deny before returning.",
    "request_id": "The request's id.",
    "status": "Only requests with this status, e.g. 'pending_approval'.",
}
JSON_TYPES = {str: "string", int: "integer", bool: "boolean", float: "number"}


def description(name: str) -> str:
    """The tool's description: its docstring, joined into plain text."""
    return " ".join((inspect.getdoc(getattr(AccessTools, name)) or "").split())


def parameters(name: str) -> dict[str, Any]:
    """JSON schema for a tool's arguments, for platforms that take function definitions."""
    sig = inspect.signature(getattr(AccessTools, name))
    properties: dict[str, Any] = {}
    required = []
    for param in list(sig.parameters.values())[1:]:
        annotation = param.annotation
        if get_origin(annotation) in (Union, types.UnionType):
            annotation = next(a for a in get_args(annotation) if a is not type(None))
        properties[param.name] = {
            "type": JSON_TYPES[annotation],
            "description": PARAMETERS[param.name],
        }
        if param.default is inspect.Parameter.empty:
            required.append(param.name)
    return {"type": "object", "properties": properties, "required": required}


def credentials_dir() -> Path:
    return Path(os.environ.get("WEIRKEY_CREDENTIALS_DIR", Path.home() / ".weirkey" / "credentials"))


def summarize(req: Request) -> dict[str, Any]:
    decision = req["decisions"][-1] if req.get("decisions") else None
    return {
        "id": req["id"],
        "status": req["status"],
        "system_id": req.get("system_id"),
        "scope": req.get("scope"),
        "policy": decision and {"outcome": decision["outcome"], "reasons": decision["reasons"]},
        "approvals": [
            {"verdict": a["verdict"], "comment": a.get("comment")} for a in req.get("approvals", [])
        ],
        "expires_at": req.get("expires_at"),
        "next": NEXT.get(req["status"], ""),
    }


class AccessTools:
    """One method per tool; each method's docstring is the tool description shown to the model.

    API errors are raised as `error(message)`, so each framework gets the exception type it
    reports back to the model instead of crashing the agent.
    """

    READ_ONLY = frozenset({"check_request", "list_my_requests", "list_systems"})
    NAMES = (
        "request_access",
        "check_request",
        "execute_change",
        "get_credentials",
        "cancel_request",
        "list_my_requests",
        "list_systems",
    )

    def __init__(
        self,
        make_client: Callable[[], Client] = Client,
        error: Callable[[str], Exception] = WeirkeyError,
    ) -> None:
        self._make_client = make_client
        self._error = error

    def _api[T](self, call: Callable[[Client], T]) -> T:
        try:
            with self._make_client() as client:
                return call(client)
        except WeirkeyError as exc:
            raise self._error(str(exc)) from exc

    @staticmethod
    def _settle(client: Client, req: Request, wait_seconds: int) -> Request:
        if wait_seconds <= 0:
            return req
        try:
            return client.wait(req["id"], timeout=min(wait_seconds, MAX_WAIT_SECONDS), current=req)
        except TimeoutError:
            return client.get(req["id"])

    def request_access(
        self,
        request: str,
        system: str | None = None,
        justification: str | None = None,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        """Ask for infrastructure access in plain language.

        Example: "restart deployment/payments in staging for 30 minutes". `system` is a system
        id from list_systems, if you know it. `wait_seconds` (up to 600) waits for a human to
        approve or deny before returning.
        """
        return summarize(
            self._api(
                lambda c: self._settle(
                    c, c.request(request, system=system, justification=justification), wait_seconds
                )
            )
        )

    def check_request(self, request_id: str, wait_seconds: int = 0) -> dict[str, Any]:
        """Get a request's status. `wait_seconds` (up to 600) waits for an approval decision."""
        return summarize(self._api(lambda c: self._settle(c, c.get(request_id), wait_seconds)))

    def execute_change(self, request_id: str) -> dict[str, Any]:
        """Have Weirkey make an approved restart or scale itself. No credentials are issued.

        The result lists each deployment changed.
        """
        req = self._api(lambda c: c.execute(request_id))
        return {**summarize(req), "result": (req.get("execution") or {}).get("result")}

    def get_credentials(self, request_id: str) -> dict[str, Any]:
        """Collect the short-lived credential for an approved request. Works only once.

        The kubeconfig is written to a private file; run kubectl with KUBECONFIG set to the
        returned path. It stops working when the request expires or is cancelled.
        """
        directory = credentials_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / f"weirkey-{Path(request_id).name[:8]}.kubeconfig"
        # Create a fresh private file before collecting: the credential can be collected only
        # once, and a pre-existing file at `path` may have looser permissions.
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".weirkey-", suffix=".kubeconfig")
        try:
            with os.fdopen(fd, "w") as f:
                issued = self._api(lambda c: c.credentials(request_id))
                f.write(issued["kubeconfig"])
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        resources = issued.get("resources") or []
        return {
            "kubeconfig_path": str(path),
            "expires_at": issued["expires_at"],
            "resources": resources,
            "usage": f"KUBECONFIG={path} kubectl logs {resources[0] if resources else '...'}",
        }

    def cancel_request(self, request_id: str) -> dict[str, Any]:
        """Cancel a request and revoke its access. Call this as soon as you are done."""
        return summarize(self._api(lambda c: c.cancel(request_id)))

    def list_my_requests(self, status: str | None = None) -> list[dict[str, Any]]:
        """List your recent requests, optionally filtered by status (e.g. 'pending_approval')."""
        return [
            summarize(r) for r in self._api(lambda c: c.list_requests(status, limit=50, mine=True))
        ]

    def list_systems(self) -> list[dict[str, Any]]:
        """List the systems you can request access to."""
        return [
            {k: s[k] for k in ("id", "name", "kind", "environment")}
            for s in self._api(lambda c: c.systems())
        ]
