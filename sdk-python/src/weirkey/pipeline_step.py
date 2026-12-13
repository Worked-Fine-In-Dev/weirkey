"""A pipeline step that asks Weirkey for access and waits: for Azure ML, SageMaker and others.

From Python (a SageMaker `@step`, a script): `request_access("scale the GPU pool", ...)`.
From a command line (an Azure ML command component): `python -m weirkey.pipeline_step ...`.

Both run `weirkey gate`, so a request still undecided after `timeout` is cancelled, and both
log only the request's id, status, system, scope and policy result, never approval records.
"""

import argparse
import contextlib
import io
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from weirkey.cli import app


class AccessNotGranted(RuntimeError):
    """The request was denied, cancelled or failed; the pipeline must stop."""


def request_access(
    request: str,
    *,
    system: str | None = None,
    action: str | None = None,
    resources: Sequence[str] = (),
    params: dict[str, Any] | None = None,
    justification: str | None = None,
    duration: int | None = None,
    timeout: float = 3600,
    execute: bool = False,
) -> dict[str, Any]:
    """Ask for access and wait; return the request summary, or raise AccessNotGranted."""
    args = ["gate", "--json", f"--timeout={timeout}"]
    args += [f"--{k}={v}" for k, v in [("system", system), ("action", action)] if v]
    args += [f"--resource={r}" for r in resources]
    args += [f"--param={k}={json.dumps(v)}" for k, v in (params or {}).items()]
    if justification:
        args.append(f"--justification={justification}")
    if duration is not None:
        args.append(f"--duration={duration}")
    if execute:
        args.append("--execute")
    out = io.StringIO()
    code: str | int | None = 0
    try:
        with contextlib.redirect_stdout(out):
            app([*args, "--", request], prog_name="weirkey")
    except SystemExit as exc:
        code = exc.code
    req = json.loads(out.getvalue()) if out.getvalue().strip() else {}
    if not req:
        raise AccessNotGranted("weirkey gate failed; its error is above")
    last = (req.get("decisions") or [None])[-1]
    shown: dict[str, Any] = {k: req.get(k) for k in ("id", "status", "system_id", "scope")}
    shown["policy"] = last and {"outcome": last["outcome"], "reasons": last["reasons"]}
    print(json.dumps(shown, indent=2))
    if code:
        want = "completed" if execute else "approved"
        raise AccessNotGranted(f"Weirkey request {req['id']} is {req['status']}, not {want}")
    return shown


def _split(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _bool(value: str) -> bool:
    if value.lower() in ("true", "1", "yes"):
        return True
    if value.lower() in ("false", "0", "no", ""):
        return False
    raise argparse.ArgumentTypeError(f"expected true or false, got {value!r}")


def main(argv: Sequence[str] | None = None) -> None:
    """Command-line form; list-valued options are comma-separated, e.g. `--param a=1,b=x`."""
    p = argparse.ArgumentParser(prog="python -m weirkey.pipeline_step", description=__doc__)
    p.add_argument("--request", required=True, help="What the pipeline needs, in plain words.")
    p.add_argument("--system")
    p.add_argument("--action")
    p.add_argument("--resources", help="Comma-separated, e.g. deployment/gpu-pool.")
    p.add_argument(
        "--params", help="Comma-separated key=value; values are JSON (e.g. [1,2]) or text."
    )
    p.add_argument("--justification")
    p.add_argument("--duration", type=int)
    p.add_argument("--timeout", type=float, default=3600)
    p.add_argument("--execute", type=_bool, default=False, help="true: Weirkey makes the change.")
    p.add_argument("--output", type=Path, help="Folder to write request.json to, once approved.")
    a = p.parse_args(argv)
    params: dict[str, Any] = {}
    # Split only before `key=`, so a JSON value like [1,2] keeps its commas.
    for item in filter(
        None, (i.strip() for i in re.split(r",(?=\s*(?:[^\s,=\[\]{}\"]+=|$))", a.params or ""))
    ):
        key, sep, value = item.partition("=")
        if not sep or not key:
            p.error(f"--params entries must look like key=value, got {item!r}")
        try:
            params[key] = json.loads(value)
        except ValueError:
            params[key] = value
    try:
        shown = request_access(
            a.request,
            system=a.system,
            action=a.action,
            resources=_split(a.resources),
            params=params,
            justification=a.justification,
            duration=a.duration,
            timeout=a.timeout,
            execute=a.execute,
        )
    except AccessNotGranted as exc:
        raise SystemExit(str(exc)) from None
    if a.output:
        a.output.mkdir(parents=True, exist_ok=True)
        (a.output / "request.json").write_text(json.dumps(shown, indent=2))


if __name__ == "__main__":
    main()
