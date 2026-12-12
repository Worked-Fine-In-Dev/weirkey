"""Databricks Workflows task that asks Weirkey for access mid-job and waits.

Run it as a Python wheel task with package `weirkey` and entry point `request_access`. Its
parameters are `weirkey gate`'s, plus `--secret-scope`: the secret scope holding Weirkey's
`url` and `token`. Without it, the task reads `WEIRKEY_API_URL` and `WEIRKEY_TOKEN`.

    "--secret-scope", "weirkey", "--system", "<system id>", "--action", "kubernetes.scale",
    "--resource", "deployment/gpu-pool", "--param", "replicas=8", "--execute",
    "--justification", "{{job.run_id}}", "--", "scale the GPU pool for training"

The task fails unless the request is approved (completed, with `--execute`), and cancels a
request still undecided after `--timeout` seconds. It logs only the request's id, status,
system, scope and policy result.
"""

import contextlib
import io
import json
import os
import sys
from collections.abc import Sequence

from weirkey.cli import app

__all__ = ["main"]


def _take_secret_scope(args: list[str]) -> tuple[str | None, list[str]]:
    scope, rest = None, []
    it = iter(args)
    for arg in it:
        if arg == "--":  # the request text follows; never read it as an option
            rest += [arg, *it]
        elif arg == "--secret-scope":
            scope = next(it, None)
            if not scope:
                raise SystemExit("error: --secret-scope needs a value")
        elif arg.startswith("--secret-scope="):
            scope = arg.removeprefix("--secret-scope=")
        else:
            rest.append(arg)
    return scope, rest


def main(argv: Sequence[str] | None = None) -> None:
    """Ask Weirkey for access and wait; exit non-zero unless approved."""
    scope, args = _take_secret_scope(list(sys.argv[1:] if argv is None else argv))
    if scope:
        from databricks.sdk import WorkspaceClient

        secrets = WorkspaceClient().dbutils.secrets
        os.environ["WEIRKEY_API_URL"] = secrets.get(scope=scope, key="url")
        os.environ["WEIRKEY_TOKEN"] = secrets.get(scope=scope, key="token")
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            app(["gate", "--json", *args], prog_name="weirkey")
        code: str | int | None = 0
    except SystemExit as exc:  # usage and gate errors are already on stderr
        code = exc.code
    req = json.loads(out.getvalue()) if out.getvalue().strip() else {}
    if not req:
        raise SystemExit(code or "weirkey gate failed; its error is above")
    # Anyone who can see the run's output sees this; print only what the job needs.
    last = (req.get("decisions") or [None])[-1]
    shown = {k: req.get(k) for k in ("id", "status", "system_id", "scope")}
    shown["policy"] = last and {"outcome": last["outcome"], "reasons": last["reasons"]}
    print(json.dumps(shown, indent=2))
    if code:
        options = args[: args.index("--")] if "--" in args else args
        want = "completed" if "--execute" in options else "approved"
        raise SystemExit(f"Weirkey request {req['id']} is {req['status']}, not {want}")
