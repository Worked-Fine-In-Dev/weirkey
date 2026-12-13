"""CI pipelines (GitHub Actions, GitLab, Azure DevOps, Jenkins, Bitbucket, CircleCI, CodeBuild,
Cloud Build, Buildkite, TeamCity, Tekton, Argo Workflows, Harness) run our step.

Weirkey starts the pipeline with the run's ID, key and workspace name (the pipeline maps it
to a directory); the job's Weirkey step plans only the approved
addresses, has Weirkey check the plan and applies it only if Weirkey allows it (see
`pipeline`). Weirkey waits for the plan within the request's window and for the apply until
the window plus `RUN_GRACE`; an apply still running then is left to finish. It keeps the
project locked until a request comes after that grace, and can still report its outcome.
A pipeline that never planned or never started its apply is cancelled.
"""

import re
from datetime import timedelta
from typing import Any

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.terraform.pipeline import OPEN, Runs, lock_key, new_key

MARGIN = timedelta(seconds=30)
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")


class CiRunner:
    """A runner that starts a pipeline and follows the run its Weirkey step reports on."""

    name: str
    setup: str  # the settings this runner needs, for the error when they're missing

    def __init__(self, runs: Runs | None) -> None:
        self._runs = runs

    def _ready(self) -> bool:
        raise NotImplementedError

    def _locks(self, plan: dict[str, Any]) -> tuple[str, ...]:
        """What one run holds: by default its directory, so other directories run alongside."""
        return (plan["repository"], plan["workspace"])

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        """Start the pipeline with the run's ID and key; returns what identifies it (`id`,
        `url`), as far as known. The key is the step's only proof that it serves this run."""
        raise NotImplementedError

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        raise NotImplementedError

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        repo, ref = cfg.get("repository"), cfg.get("ref", "main")
        if not isinstance(repo, str) or not REPOSITORY.match(repo):
            raise InvalidInputError(f"{grant.system_name} needs config.repository, like acme/infra")
        if not isinstance(ref, str) or not ref or len(ref) > 255:
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        return {"repository": repo, "ref": ref}

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        if not (self._ready() and self._runs):
            raise ExecutorError(f"{self.name} is not set up here; set {self.setup}")
        runs = self._runs
        key = lock_key(self.name, *self._locks(plan))
        run_key = new_key()
        rid = runs.open(grant, plan, self.name, key, plan["ref"], run_key)
        result: dict[str, Any] = {
            "runner": self.name,
            "run": rid,
            "repository": plan["repository"],
            "ref": plan["ref"],
            "workspace": plan["workspace"],
        }
        pipeline: dict[str, Any] = {}
        finished = False
        try:
            pipeline = self._start(plan, rid, run_key)
            result.update({k: v for k, v in pipeline.items() if k == "url"})
            run = runs.wait(rid, grant.expires_at, lambda r: r["state"] != "dispatched")
            if run["state"] in ("refused", "failed"):
                raise ExecutorError(f"{run['detail']}")
            if run["state"] == "dispatched":
                raise ExecutorError(
                    "the window ended before the pipeline's Weirkey step reported a plan; "
                    "nothing was applied"
                )
            result["changes"] = run["changes"]
            if plan["action"] == "terraform.plan":
                finished = True
                return {**result, "applied": False}
            until = grant.expires_at + RUN_GRACE - MARGIN
            runs.wait(rid, until, lambda r: r["state"] not in OPEN)
        finally:
            final = runs.close(rid)
            if final["state"] == "closed" and not finished and pipeline:
                self._cancel(plan, pipeline)
        state = final["state"]
        if state == "applied":
            return {**result, "changes": final["changes"], "applied": True}
        if state == "applying":
            return {**result, "applied": False, "status": "applying"}
        if state in ("failed", "refused"):
            raise ExecutorError(f"the pipeline's apply failed: {final['detail']}")
        raise ExecutorError(
            "the pipeline didn't start Weirkey's apply in time; nothing was applied"
        )
