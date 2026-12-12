"""The body of the Kubeflow Pipelines component in `weirkey.kubeflow`.

Kept free of `kfp` imports so it can be tested without it; KFP copies this function's source
into the step's container, so it imports what it needs inside.
"""

from typing import Any


def request_access(
    text: str,
    system: str = "",
    action: str = "",
    resources: list[str] | None = None,
    params: dict[str, Any] | None = None,
    duration_seconds: int = 3600,
    justification: str = "",
    execute: bool = False,
    timeout_seconds: int = 3600,
) -> str:
    """Ask Weirkey for access and wait; return the request id, or fail unless approved."""
    import contextlib
    import io
    import json
    import sys

    from weirkey.cli import app

    args = ["gate", text, "--json", "--timeout", str(timeout_seconds)]
    if system:
        args += ["--system", system]
    if justification:
        args += ["--justification", justification]
    if action:
        args += ["--action", action, "--duration", str(duration_seconds)]
        args += [arg for r in resources or [] for arg in ("--resource", r)]
        args += [
            arg for k, v in (params or {}).items() for arg in ("--param", f"{k}={json.dumps(v)}")
        ]
    if execute:
        args.append("--execute")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = app(args, prog_name="weirkey", standalone_mode=False)
    shown = out.getvalue()
    sys.stdout.write(shown)
    req = json.loads(shown) if shown.strip() else {}
    if code or not req:
        raise RuntimeError(
            f"Weirkey request {req.get('id', '(not created)')} is {req.get('status', 'failed')}, "
            f"not {'completed' if execute else 'approved'}"
        )
    return str(req["id"])
