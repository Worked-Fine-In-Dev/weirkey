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

    from weirkey.cli import app

    def whole(v: Any) -> Any:  # KFP passes every number in a dict as a float
        if isinstance(v, float) and v.is_integer():
            return int(v)
        if isinstance(v, dict):
            return {k: whole(x) for k, x in v.items()}
        if isinstance(v, list):
            return [whole(x) for x in v]
        return v

    args = ["gate", "--json", "--timeout", str(timeout_seconds)]
    if system:
        args += ["--system", system]
    if justification:
        args += ["--justification", justification]
    if action:
        args += ["--action", action, "--duration", str(duration_seconds)]
    # Passed even without an action, so gate rejects them instead of dropping them.
    args += [arg for r in resources or [] for arg in ("--resource", r)]
    args += [
        arg for k, v in whole(params or {}).items() for arg in ("--param", f"{k}={json.dumps(v)}")
    ]
    if execute:
        args.append("--execute")
    # `--` so request text starting with a dash is never read as an option.
    args += ["--", text]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = app(args, prog_name="weirkey", standalone_mode=False)
    req = json.loads(out.getvalue()) if out.getvalue().strip() else {}
    if not req:
        raise RuntimeError("weirkey gate failed; its error is above")
    # Anyone who can read the logs sees this; print only what the run needs.
    last = (req.get("decisions") or [None])[-1]
    shown = {k: req.get(k) for k in ("id", "status", "system_id", "scope")}
    shown["policy"] = last and {"outcome": last["outcome"], "reasons": last["reasons"]}
    print(json.dumps(shown, indent=2))
    if code:
        want = "completed" if execute else "approved"
        raise RuntimeError(f"Weirkey request {req['id']} is {req['status']}, not {want}")
    return str(req["id"])
