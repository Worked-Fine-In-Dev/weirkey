"""Terraform executor (also runs OpenTofu, with WEIRKEY_TERRAFORM_BIN=tofu).

Weirkey runs Terraform itself and hands out no credentials: a credential that can apply a plan
can change anything its provider can reach, far more than was approved. The cloud credentials
stay with Weirkey (its environment or workload identity) and never reach the requester.

Each approved request names Terraform resource addresses. Weirkey plans with `-target` for
each, reads the saved plan, and refuses it if any change falls outside those addresses or is a
kind of change the action doesn't allow (terraform.apply never deletes or replaces;
terraform.destroy only deletes). Only then does it apply that exact saved plan.

State lives only in a remote backend; configurations that keep it locally are refused, and
Weirkey never stores a copy. Each run works on a temporary copy of the configuration root. If
Terraform applied changes but couldn't save the new state, it writes `errored.tfstate` there;
Weirkey retries pushing it to the backend, and the file is deleted with the copy either way.
"""

import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Credential, Grant
from weirkey_server.models import utcnow

log = logging.getLogger(__name__)

ACTIONS = {"terraform.plan", "terraform.apply", "terraform.destroy"}
ALLOWED_CHANGES = {
    "terraform.plan": {"create", "update", "delete"},
    "terraform.apply": {"create", "update"},
    "terraform.destroy": {"delete"},
}
_IDENT = r"[A-Za-z_][A-Za-z0-9_-]*"
_KEY = r'(?:\[(?:[0-9]+|"[^"\\\]]*")\])?'
ADDRESS = re.compile(rf"^(?:module\.{_IDENT}{_KEY}\.)*{_IDENT}\.{_IDENT}{_KEY}$")
WORKSPACE = re.compile(r"^[A-Za-z0-9_-]{1,90}$")
LOCK_TIMEOUT = "-lock-timeout=60s"
STOP_SECONDS = 30  # after an interrupt, how long Terraform gets to release its state lock
MAX_ERROR = 2000
ERRORED_STATE = "errored.tfstate"
PUSH_ATTEMPTS = 5
PUSH_BACKOFF = 5.0  # seconds before the first retry; doubles after each
# Each push gets the rest of the window, and at least this long even after the window ends: the
# state must reach the backend. Longer than LOCK_TIMEOUT, so waiting for the lock fits.
PUSH_TIMEOUT = 120.0
# Left out of the per-run copy: Terraform's working data and any stray local state files.
NOT_COPIED = shutil.ignore_patterns(".terraform", "*.tfstate", "*.tfstate.backup")

Runner = Callable[[list[str], Path, dict[str, str], float], str]


def parse_address(ref: str) -> str:
    if ref.startswith("data.") or ".data." in ref or not ADDRESS.match(ref):
        raise InvalidInputError(
            f"unsupported Terraform resource {ref!r}; use a resource address such as "
            'aws_instance.web, aws_instance.web["a"] or module.app.aws_instance.web'
        )
    return ref


def workspace_for(grant: Grant) -> str:
    """The system's workspace, or one from `workspaces` if the request names it."""
    default = grant.system_config.get("workspace") or "default"
    ws = grant.scope.get("params", {}).get("workspace") or default
    if not isinstance(ws, str) or not WORKSPACE.match(ws):
        raise InvalidInputError(f"invalid workspace {ws!r}")
    allowed = grant.system_config.get("workspaces")
    if allowed is None:
        allowed = [default]
    if ws not in allowed:
        raise InvalidInputError(f"workspace {ws!r} is not allowed on {grant.system_name}")
    return ws


def in_scope(address: str, approved: list[str]) -> bool:
    """Whether a planned change's address is one of the approved ones or inside one."""
    return any(address == a or address.startswith((f"{a}[", f"{a}.")) for a in approved)


def run_command(args: list[str], cwd: Path, env: dict[str, str], timeout: float) -> str:
    """Run Terraform; on timeout interrupt it first so it can release the state lock."""
    # Its own process group, so the interrupt and the kill also reach provisioners and other
    # programs Terraform started, as Ctrl-C in a terminal would.
    with subprocess.Popen(  # noqa: S603 - fixed binary, no shell, validated arguments
        args,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _signal_group(proc, signal.SIGINT)
            try:
                proc.communicate(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)
                proc.communicate()
            raise ExecutorError(
                f"terraform {args[1]} did not finish before the window ended"
            ) from None
    if proc.returncode != 0:
        detail = (err or out).strip()[-MAX_ERROR:]
        raise ExecutorError(f"terraform {args[1]} failed: {detail}")
    return out


def _signal_group(proc: subprocess.Popen[str], sig: signal.Signals) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, sig)


class TerraformExecutor:
    def __init__(
        self,
        binary: str = "terraform",
        root: str | None = None,
        runner: Runner = run_command,
    ) -> None:
        self._binary = binary
        self._root = Path(root).resolve() if root else None
        self._runner = runner
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _working_dir(self, grant: Grant) -> Path:
        if self._root is None:
            raise InvalidInputError("Terraform is not set up here; set WEIRKEY_TERRAFORM_ROOT")
        rel = grant.system_config.get("working_dir")
        if not isinstance(rel, str) or not rel:
            raise InvalidInputError(f"{grant.system_name} has no working_dir in its config")
        path = (self._root / rel).resolve()
        if not path.is_relative_to(self._root):
            raise InvalidInputError(f"working_dir of {grant.system_name} is outside the root")
        return path

    def plan(self, grant: Grant) -> dict[str, Any]:
        action = grant.scope["action"]
        if action not in ACTIONS:
            raise InvalidInputError(f"the Terraform executor does not support {action}")
        targets = sorted({parse_address(r) for r in grant.scope["resources"]})
        return {
            "executor": "terraform",
            "mode": "run",
            "action": action,
            "working_dir": str(self._working_dir(grant)),
            "workspace": workspace_for(grant),
            "targets": targets,
        }

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        raise InvalidInputError("Weirkey runs Terraform itself and issues no credentials")

    def revoke(self, plan: dict[str, Any]) -> None:
        return  # nothing was handed out

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        cwd = Path(plan["working_dir"])
        if not cwd.is_dir():
            raise ExecutorError(f"working directory {cwd} does not exist")
        # A run waiting for the directory could start after its request was cancelled, so a
        # busy directory fails the run instead.
        lock = self._lock(cwd)
        if not lock.acquire(blocking=False):
            raise ExecutorError(f"another Terraform run is using {cwd}; try again when it ends")
        try:
            return self._run(grant, plan, cwd)
        finally:
            lock.release()

    def _run(self, grant: Grant, plan: dict[str, Any], cwd: Path) -> dict[str, Any]:
        if self._root is None or not cwd.is_relative_to(self._root):
            raise ExecutorError(f"working directory {cwd} is outside WEIRKEY_TERRAFORM_ROOT")
        with tempfile.TemporaryDirectory(prefix="weirkey-tf-") as tmp:
            planfile = str(Path(tmp) / "plan")
            data_dir = Path(tmp) / "data"
            # The whole root, so modules referenced by relative paths come along.
            _writable_copy(self._root, Path(tmp) / "config")
            workdir = Path(tmp) / "config" / cwd.relative_to(self._root)
            # Providers and external programs in the configuration see this environment, so
            # Weirkey's own secrets (evidence key, tokens, database URL) are left out.
            env = {k: v for k, v in os.environ.items() if not k.startswith("WEIRKEY_")}
            env |= {
                "TF_IN_AUTOMATION": "1",
                "TF_INPUT": "0",
                "TF_WORKSPACE": plan["workspace"],
                "TF_DATA_DIR": str(data_dir),
            }

            def tf(*args: str, at_least: float | None = None) -> str:
                if at_least is None:
                    limit = _seconds_left(grant.expires_at)
                else:
                    left = (grant.expires_at + RUN_GRACE - utcnow()).total_seconds()
                    limit = max(at_least, left - STOP_SECONDS)
                return self._runner([self._binary, *args], workdir, env, limit)

            tf("init", "-input=false", "-no-color", "-lockfile=readonly")
            _require_remote_backend(data_dir)
            destroy = ["-destroy"] if plan["action"] == "terraform.destroy" else []
            targets = [f"-target={t}" for t in plan["targets"]]
            tf(
                "plan",
                "-input=false",
                "-no-color",
                LOCK_TIMEOUT,
                f"-out={planfile}",
                *destroy,
                *targets,
            )
            changes = _changes(tf("show", "-json", "-no-color", planfile))
            _check(changes, plan["targets"], plan["action"])
            applied = plan["action"] != "terraform.plan" and bool(changes)
            if applied:
                try:
                    tf("apply", "-input=false", "-no-color", LOCK_TIMEOUT, planfile)
                except ExecutorError as exc:
                    if (workdir / ERRORED_STATE).exists():
                        _push_errored_state(tf, grant, changes, exc, workdir / ERRORED_STATE)
                    raise
        return {"workspace": plan["workspace"], "changes": changes, "applied": applied}

    def _lock(self, cwd: Path) -> threading.Lock:
        # One run per working directory at a time.
        with self._locks_guard:
            return self._locks.setdefault(str(cwd), threading.Lock())


def _seconds_left(expires_at: datetime) -> float:
    left = (expires_at + RUN_GRACE - utcnow()).total_seconds() - STOP_SECONDS
    if left <= 0:
        raise ExecutorError("the approval window has ended")
    return left


def _push_errored_state(
    tf: Callable[..., str],
    grant: Grant,
    changes: list[dict[str, Any]],
    failure: ExecutorError,
    errored: Path,
) -> None:
    """Terraform applied changes but couldn't save the state; push it to the backend."""
    addresses = ", ".join(c["address"] for c in changes)
    if _encrypted(errored):
        log.error("encrypted Terraform state for %s could not be saved", grant.request_id)
        raise ExecutorError(
            "Terraform applied changes but could not save the new state to the backend. The "
            "state is encrypted, which state push can't read, so Weirkey couldn't push it and "
            f"keeps no copy. The backend may be missing changes to: {addresses}. Import or "
            "reconcile them (tofu import) before anything else runs against this state"
        ) from failure
    delay = PUSH_BACKOFF
    for attempt in range(PUSH_ATTEMPTS):
        if attempt:
            time.sleep(delay)
            delay *= 2
        try:
            tf("state", "push", LOCK_TIMEOUT, ERRORED_STATE, at_least=PUSH_TIMEOUT)
        except ExecutorError:
            continue
        log.warning("pushed Terraform state for %s after a failed save", grant.request_id)
        raise ExecutorError(
            "Terraform could not save the state after applying; Weirkey pushed it to the "
            f"backend on retry, so the state is up to date. Check the changes: {failure}"
        ) from failure
    log.error("Terraform state for %s could not be saved to the backend", grant.request_id)
    raise ExecutorError(
        "Terraform applied changes but could not save the new state to the backend, and "
        "Weirkey's retries failed too. Weirkey keeps no copy of state, so the backend may be "
        f"missing changes to: {addresses}. Import or reconcile them (terraform import) before "
        "anything else runs against this state"
    ) from failure


def _encrypted(state: Path) -> bool:
    # OpenTofu state encryption replaces the resources with this field.
    try:
        return "encrypted_data" in json.loads(state.read_text())
    except (OSError, ValueError, TypeError):
        return False


def _writable_copy(src: Path, dst: Path) -> None:
    # Links stay links: Terraform resolves a local module's own relative sources from where its
    # link points. Copies keep the source's modes, so a read-only mount would stay read-only.
    shutil.copytree(src, dst, symlinks=True, ignore=NOT_COPIED)
    for d, _, _ in os.walk(dst):
        Path(d).chmod(0o700)


def _require_remote_backend(data_dir: Path) -> None:
    # init records the configured backend here; there is none when state is kept locally.
    try:
        backend = json.loads((data_dir / "terraform.tfstate").read_text()).get("backend") or {}
    except (OSError, ValueError, AttributeError):
        backend = {}
    # inmem keeps state inside the Terraform process, so it is gone when the run ends.
    if backend.get("type") in (None, "local", "inmem"):
        raise ExecutorError(
            "this configuration keeps Terraform state locally; Weirkey needs a remote backend "
            "(a backend or cloud block), so nothing was planned"
        )


def _changes(show_json: str) -> list[dict[str, Any]]:
    try:
        doc = json.loads(show_json)
    except ValueError as exc:
        raise ExecutorError("terraform show returned no JSON") from exc
    changes = []
    for rc in doc.get("resource_changes") or []:
        actions = [a for a in rc.get("change", {}).get("actions", []) if a not in ("no-op", "read")]
        if actions:
            changes.append({"address": rc["address"], "actions": actions})
    return changes


def _check(changes: list[dict[str, Any]], targets: list[str], action: str) -> None:
    outside = [c["address"] for c in changes if not in_scope(c["address"], targets)]
    if outside:
        raise ExecutorError(
            f"the plan changes resources outside the approval: {', '.join(outside)}; "
            "nothing was applied"
        )
    allowed = ALLOWED_CHANGES[action]
    wrong = [
        f"{c['address']} ({'+'.join(c['actions'])})"
        for c in changes
        if not set(c["actions"]) <= allowed
    ]
    if wrong:
        raise ExecutorError(
            f"{action} may not make these changes: {', '.join(wrong)}; nothing was applied"
        )
