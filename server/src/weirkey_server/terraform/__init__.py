"""Terraform executor: Weirkey hands approved changes to the team's own Terraform runner.

Weirkey doesn't run Terraform. The runner (HCP Terraform, Spacelift, Atlantis, a CI pipeline)
keeps the state, the locks and the cloud credentials, and survives restarts; Weirkey holds only
a token for the runner, which never reaches the requester.

Each approved request names Terraform resource addresses. Weirkey starts a run that targets
them, waits for its plan, and checks every planned change: it must be to an approved address,
and a kind of change the action allows (terraform.apply never deletes or replaces;
terraform.destroy only deletes). Only then does Weirkey confirm the apply; otherwise it
discards the run, as it does if the request is cancelled before then. Once confirmed, the
apply belongs to the runner: Weirkey reports the outcome if it finishes within the request's
window, and never cancels it.
"""

import re
from typing import Any, Protocol

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Credential, Grant, is_name_list

ACTIONS = {"terraform.plan", "terraform.apply", "terraform.destroy"}
ALLOWED_CHANGES = {
    "terraform.plan": {"create", "update", "delete", "import", "move"},
    "terraform.apply": {"create", "update", "import", "move"},
    "terraform.destroy": {"delete"},
}
_IDENT = r"[A-Za-z_][A-Za-z0-9_-]*"
_KEY = r'(?:\[(?:[0-9]+|"[^"\\\]]*")\])?'
ADDRESS = re.compile(rf"^(?:module\.{_IDENT}{_KEY}\.)*{_IDENT}\.{_IDENT}{_KEY}$")
MODULES = re.compile(rf"^(?:module\.{_IDENT}{_KEY}\.)*")
# Atlantis project names may hold "/" and "."; no ".." so none reads as a path upward.
# A CI pipeline's workspace is a directory, so "." is the repository root.
WORKSPACE = re.compile(r"^(?:\.|(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./-]{0,89})$")


class Runner(Protocol):
    name: str

    def describe(self, grant: Grant) -> dict[str, Any]:
        """Check the system's config for this runner and return what the run needs."""
        ...

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        """Start the targeted run, check its plan, then confirm or discard it."""
        ...


def parse_address(ref: str) -> str:
    if not ADDRESS.match(ref) or MODULES.sub("", ref).startswith("data."):
        raise InvalidInputError(
            f"unsupported Terraform resource {ref!r}; use a resource address such as "
            'aws_instance.web, aws_instance.web["a"] or module.app.aws_instance.web'
        )
    return ref


def workspace_for(grant: Grant) -> str:
    """The system's workspace, or one from `workspaces` if the request names it."""
    default = grant.system_config.get("workspace")
    ws = grant.scope.get("params", {}).get("workspace") or default
    if not isinstance(ws, str) or not WORKSPACE.match(ws):
        raise InvalidInputError(
            f"invalid workspace {ws!r}" if ws else f"{grant.system_name} has no workspace set"
        )
    allowed = grant.system_config.get("workspaces")
    if allowed is None:
        allowed = [default]
    elif not is_name_list(allowed):
        raise InvalidInputError(f"config.workspaces on {grant.system_name} must be a list of names")
    if ws not in allowed:
        raise InvalidInputError(f"workspace {ws!r} is not allowed on {grant.system_name}")
    return ws


def in_scope(address: str, approved: list[str]) -> bool:
    """Whether a planned change's address is one of the approved ones or inside one."""
    return any(address == a or address.startswith((f"{a}[", f"{a}.")) for a in approved)


def changes(plan_json: dict[str, Any]) -> list[dict[str, Any]]:
    """The changes in a JSON plan (`terraform show -json`), without no-ops and reads.

    Imports and moves change the state even when Terraform calls them no-ops, so they count.
    """
    found = []
    for rc in plan_json.get("resource_changes") or []:
        change = rc.get("change", {})
        actions = [a for a in change.get("actions", []) if a not in ("no-op", "read")]
        if change.get("importing") is not None:
            actions.append("import")
        if rc.get("previous_address"):
            actions.append("move")
        if actions:
            entry = {"address": rc["address"], "actions": actions}
            if rc.get("previous_address"):
                entry["previous_address"] = rc["previous_address"]
            found.append(entry)
    return found


def check(found: list[dict[str, Any]], targets: list[str], action: str) -> None:
    outside = [
        a
        for c in found
        for a in (c["address"], c.get("previous_address"))
        if a and not in_scope(a, targets)
    ]
    if outside:
        raise ExecutorError(
            f"the plan changes resources outside the approval: {', '.join(outside)}; "
            "nothing was applied"
        )
    allowed = ALLOWED_CHANGES[action]
    wrong = [
        f"{c['address']} ({'+'.join(c['actions'])})"
        for c in found
        if not set(c["actions"]) <= allowed
    ]
    if wrong:
        raise ExecutorError(
            f"{action} may not make these changes: {', '.join(wrong)}; nothing was applied"
        )


class TerraformExecutor:
    """Systems of kind `terraform`; `config.runner` picks the runner that carries out the run."""

    def __init__(self, runners: dict[str, Runner]) -> None:
        self._runners = runners

    def _runner(self, name: Any) -> Runner:
        runner = self._runners.get(name) if isinstance(name, str) else None
        if runner is None:
            known = ", ".join(sorted(self._runners))
            raise InvalidInputError(f"config.runner must be one of: {known}")
        return runner

    def plan(self, grant: Grant) -> dict[str, Any]:
        action = grant.scope["action"]
        if action not in ACTIONS:
            raise InvalidInputError(f"the Terraform executor does not support {action}")
        runner = self._runner(grant.system_config.get("runner"))
        return {
            "executor": "terraform",
            "mode": "run",
            "action": action,
            "runner": runner.name,
            "workspace": workspace_for(grant),
            "targets": sorted({parse_address(r) for r in grant.scope["resources"]}),
            **runner.describe(grant),
        }

    def issue(self, grant: Grant, plan: dict[str, Any]) -> Credential:
        raise InvalidInputError("Terraform requests are run by the runner; use execute")

    def revoke(self, plan: dict[str, Any]) -> None:
        return  # nothing was handed out

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        return self._runner(plan["runner"]).run(grant, plan)

    def recover(self) -> None:
        """Let runners undo what a run that stopped midway (a pod restart) left behind."""
        for runner in self._runners.values():
            recover = getattr(runner, "recover", None)
            if recover is not None:
                recover()
