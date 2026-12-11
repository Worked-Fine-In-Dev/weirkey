"""MCP server that lets AI agents ask Weirkey for access: `weirkey mcp` (needs `weirkey[mcp]`).

Agents can request, wait, have Weirkey make an approved change, collect credentials and cancel.
They cannot approve: that needs a human, through Slack, the CLI or the API. Credentials are
written to a private file and never returned to the model.
"""

import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from weirkey import __version__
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


def build_server(make_client: Callable[[], Client] = Client) -> MCPServer:
    server = MCPServer("weirkey", instructions=INSTRUCTIONS, version=__version__)

    def api[T](call: Callable[[Client], T]) -> T:
        try:
            with make_client() as client:
                return call(client)
        except WeirkeyError as exc:
            raise ToolError(str(exc)) from exc

    def settle(client: Client, req: Request, wait_seconds: int) -> Request:
        if wait_seconds <= 0:
            return req
        try:
            return client.wait(req["id"], timeout=min(wait_seconds, MAX_WAIT_SECONDS), current=req)
        except TimeoutError:
            return client.get(req["id"])

    @server.tool()
    def request_access(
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
            api(
                lambda c: settle(
                    c, c.request(request, system=system, justification=justification), wait_seconds
                )
            )
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def check_request(request_id: str, wait_seconds: int = 0) -> dict[str, Any]:
        """Get a request's status. `wait_seconds` (up to 600) waits for an approval decision."""
        return summarize(api(lambda c: settle(c, c.get(request_id), wait_seconds)))

    @server.tool()
    def execute_change(request_id: str) -> dict[str, Any]:
        """Have Weirkey make an approved restart or scale itself. No credentials are issued.

        The result lists each deployment changed.
        """
        req = api(lambda c: c.execute(request_id))
        return {**summarize(req), "result": (req.get("execution") or {}).get("result")}

    @server.tool()
    def get_credentials(request_id: str) -> dict[str, Any]:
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
                issued = api(lambda c: c.credentials(request_id))
                f.write(issued["kubeconfig"])
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return {
            "kubeconfig_path": str(path),
            "expires_at": issued["expires_at"],
            "usage": f"KUBECONFIG={path} kubectl ...",
        }

    @server.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True))
    def cancel_request(request_id: str) -> dict[str, Any]:
        """Cancel a request and revoke its access. Call this as soon as you are done."""
        return summarize(api(lambda c: c.cancel(request_id)))

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_my_requests(status: str | None = None) -> list[dict[str, Any]]:
        """List your recent requests, optionally filtered by status (e.g. 'pending_approval')."""
        return [summarize(r) for r in api(lambda c: c.list_requests(status, limit=50, mine=True))]

    @server.tool(annotations=ToolAnnotations(read_only_hint=True))
    def list_systems() -> list[dict[str, Any]]:
        """List the systems you can request access to."""
        return [
            {k: s[k] for k in ("id", "name", "kind", "environment")}
            for s in api(lambda c: c.systems())
        ]

    return server


def main() -> None:
    build_server().run("stdio")
