"""Atlantis, through its API and a workflow whose steps check in with Weirkey.

Atlantis's API can't target resources or show a plan before applying, so the project's
workflow must be Weirkey's: `weirkey terraform plan` plans only the approved addresses and
asks Weirkey to check the plan, and `weirkey terraform apply` applies it only if Weirkey
still allows it (see `pipeline`). Weirkey asks Atlantis to plan first; only if Weirkey's step
reported a plan it accepted does it ask Atlantis to apply, so a project on another workflow
never applies. Each system's `workspace` is an Atlantis project name.
"""

import re
from datetime import timedelta
from typing import Any

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import RUN_GRACE, Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform.pipeline import Runs, lock_key

MARGIN = timedelta(seconds=30)
REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
VCS = {"Github", "Gitlab", "BitbucketCloud", "BitbucketServer", "AzureDevops", "Gitea"}


class Atlantis:
    name = "atlantis"

    def __init__(
        self,
        url: str | None,
        token: str | None,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = (url or "").rstrip("/")
        self._token = token
        self._runs = runs
        self._transport = transport

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        repo, ref, vcs = cfg.get("repository"), cfg.get("ref", "main"), cfg.get("vcs", "Github")
        if not isinstance(repo, str) or not REPOSITORY.match(repo):
            raise InvalidInputError(f"{grant.system_name} needs config.repository, like acme/infra")
        if not isinstance(ref, str) or not ref or len(ref) > 255:
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        if vcs not in VCS:
            raise InvalidInputError(f"config.vcs must be one of: {', '.join(sorted(VCS))}")
        return {"repository": repo, "ref": ref, "vcs": vcs}

    def run(self, grant: Grant, plan: dict[str, Any]) -> dict[str, Any]:
        if not (self._url and self._token and self._runs):
            raise ExecutorError(
                "Atlantis is not set up here; set WEIRKEY_ATLANTIS_URL, WEIRKEY_ATLANTIS_TOKEN "
                "and WEIRKEY_ATLANTIS_RUNNER_TOKEN"
            )
        runs, project = self._runs, plan["workspace"]
        key = lock_key(self.name, plan["repository"], project)
        rid = runs.open(grant, plan, self.name, key, plan["ref"])
        result: dict[str, Any] = {
            "runner": self.name,
            "run": rid,
            "repository": plan["repository"],
            "ref": plan["ref"],
            "project": project,
        }
        body = {
            "Repository": plan["repository"],
            "Ref": plan["ref"],
            "Type": plan["vcs"],
            "Projects": [project],
        }
        try:
            said = self._call("plan", body, grant.expires_at - utcnow())
            if said is None:
                raise ExecutorError(
                    "the window ended before Atlantis finished the plan; nothing was applied"
                )
            run = runs.get(rid)
            self._planned(run, said)
            result["changes"] = run["changes"]
            if plan["action"] == "terraform.plan" or not run["changes"]:
                return {**result, "applied": False}
            if utcnow() >= grant.expires_at:
                raise ExecutorError(
                    "the window ended before Weirkey could start the apply; nothing was applied"
                )
            # Only now can the apply ticket the plan step left be used.
            opened = runs.open_apply(rid)
            if opened["state"] != "planned":
                raise ExecutorError(f"{opened['detail']}")
            said = self._call("apply", body, grant.expires_at + RUN_GRACE - MARGIN - utcnow())
        finally:
            final = runs.close(rid)
        state = final["state"]
        if state == "applied" and said:
            # The run says applied, but the workflow running Weirkey's step failed.
            raise ExecutorError(
                "a Weirkey step reported the apply as done, but Atlantis's apply failed, so "
                f"Weirkey can't confirm the change: {said}"
            )
        if state == "applied":
            return {**result, "changes": final["changes"], "applied": True}
        if state == "applying":
            return {**result, "applied": False, "status": "applying"}
        if state in ("failed", "refused"):
            raise ExecutorError(f"the Atlantis apply failed: {final['detail']}")
        raise ExecutorError(
            "Atlantis didn't run Weirkey's apply step, so nothing was applied"
            + (f": {said}" if said else "")
        )

    def _planned(self, run: dict[str, Any], said: str) -> None:
        if run["state"] == "planned":
            return
        if run["state"] in ("refused", "failed"):
            raise ExecutorError(f"{run['detail']}")
        raise ExecutorError(
            "Atlantis planned without Weirkey's step, so Weirkey can't check the plan and "
            "nothing was applied; give the project the weirkey workflow"
            + (f" (Atlantis said: {said})" if said else "")
        )

    def _call(self, command: str, body: dict[str, Any], wait: timedelta) -> str | None:
        """Run an Atlantis command; returns its error text, or None if it outlasted `wait`."""
        seconds = max(wait.total_seconds(), 1.0)
        timeout = httpx.Timeout(30.0, read=seconds)
        headers = {"X-Atlantis-Token": self._token or ""}
        try:
            with httpx.Client(timeout=timeout, transport=self._transport) as http:
                resp = http.post(f"{self._url}/api/{command}", json=body, headers=headers)
        except httpx.TimeoutException:
            return None
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Atlantis request failed: {type(exc).__name__}") from None
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Atlantis refused the token ({resp.status_code})")
        if resp.is_success:
            return _project_error(resp)
        return f"{resp.status_code} {resp.text[:300]}".strip()


def _project_error(resp: httpx.Response) -> str:
    try:
        doc = resp.json()
    except ValueError:
        return ""
    errors = [
        str(p.get("Error") or p.get("Failure"))
        for p in (doc.get("ProjectResults") or [])
        if isinstance(p, dict) and (p.get("Error") or p.get("Failure"))
    ]
    return "; ".join(errors)[:300]
