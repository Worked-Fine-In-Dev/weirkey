"""GitLab CI: Weirkey starts a pipeline whose `weirkey` job runs Weirkey's step.

The project's `.gitlab-ci.yml` declares the `weirkey_run`, `weirkey_run_key` and `workspace`
pipeline inputs (GitLab 17.10 or later) and a job that runs `weirkey terraform run` after `terraform
init`; see `examples/gitlab-ci/weirkey.gitlab-ci.yml`. Weirkey's token needs the `api` scope and a
role that may run pipelines on `config.ref`.
"""

import contextlib
from typing import Any
from urllib.parse import quote

import httpx

from weirkey_server.errors import ExecutorError
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30.0


class GitLabCi(CiRunner):
    name = "gitlab-ci"
    setup = "WEIRKEY_GITLAB_TOKEN and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        token: str | None,
        url: str,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._token = token
        self._api = url.rstrip("/") + "/api/v4"
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._token)

    def _post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        headers = {"PRIVATE-TOKEN": self._token or ""}
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.post(f"{self._api}{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"GitLab request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        project = quote(plan["repository"], safe="")
        body = {
            "ref": plan["ref"],
            "inputs": {
                "weirkey_run": run_id,
                "weirkey_run_key": run_key,
                "workspace": plan["workspace"],
            },
        }
        resp = self._post(f"/projects/{project}/pipeline", body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"GitLab refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"GitLab has no project {plan['repository']}")
        if not resp.is_success:
            raise ExecutorError(
                f"GitLab didn't start a pipeline on {plan['ref']} ({resp.status_code}): "
                f"{_message(resp)}; .gitlab-ci.yml needs the weirkey_run, weirkey_run_key and "
                "workspace inputs"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int):
            raise ExecutorError("GitLab started a pipeline but didn't say which")
        return {"id": doc["id"], "url": doc.get("web_url")}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        project = quote(plan["repository"], safe="")
        # Best effort: Weirkey closed the run, so the pipeline can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._post(f"/projects/{project}/pipelines/{int(pipeline['id'])}/cancel")


def _message(resp: httpx.Response) -> str:
    try:
        doc = resp.json()
        return str(doc.get("message") or doc.get("error") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
