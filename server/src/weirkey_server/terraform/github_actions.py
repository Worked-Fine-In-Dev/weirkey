"""GitHub Actions: Weirkey dispatches a workflow whose job runs Weirkey's step.

The workflow (`config.workflow`, default `weirkey.yml`) takes `weirkey_run`, `weirkey_run_key`
and `workspace` inputs and runs the `actions/terraform` action of this repository after
`terraform init`; see `examples/github-actions/weirkey.yml`.
Weirkey's token only needs Actions write access to dispatch and cancel runs.
"""

import contextlib
import re
from typing import Any
from urllib.parse import quote

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30.0
WORKFLOW = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")


class GitHubActions(CiRunner):
    name = "github-actions"
    setup = "WEIRKEY_GITHUB_ACTIONS_TOKEN and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        token: str | None,
        api_url: str,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._token = token
        self._api = api_url.rstrip("/")
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._token)

    def describe(self, grant: Grant) -> dict[str, Any]:
        workflow = grant.system_config.get("workflow", "weirkey.yml")
        if not isinstance(workflow, str) or not WORKFLOW.match(workflow):
            raise InvalidInputError(
                "config.workflow must be a workflow file name, like weirkey.yml"
            )
        return {**super().describe(grant), "workflow": workflow}

    def _post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.post(f"{self._api}{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"GitHub request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        repo, workflow = plan["repository"], quote(plan["workflow"], safe="")
        body = {
            "ref": plan["ref"],
            "inputs": {
                "weirkey_run": run_id,
                "weirkey_run_key": run_key,
                "workspace": plan["workspace"],
            },
            "return_run_details": True,
        }
        resp = self._post(f"/repos/{repo}/actions/workflows/{workflow}/dispatches", body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"GitHub refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"GitHub has no workflow {plan['workflow']} in {repo}")
        if not resp.is_success:
            raise ExecutorError(
                f"GitHub didn't start {plan['workflow']} ({resp.status_code}): "
                f"{_message(resp)}; it needs the weirkey_run, weirkey_run_key and workspace inputs"
            )
        try:
            doc = resp.json() if resp.content else {}
        except ValueError:
            doc = {}
        if not isinstance(doc, dict) or "workflow_run_id" not in doc:
            return {"dispatched": True}
        return {"id": doc["workflow_run_id"], "url": doc.get("html_url")}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        if "id" not in pipeline:
            return
        # Best effort: Weirkey closed the run, so the pipeline can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._post(f"/repos/{plan['repository']}/actions/runs/{int(pipeline['id'])}/cancel")


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message", ""))[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
