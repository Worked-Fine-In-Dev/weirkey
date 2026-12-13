"""Buildkite: Weirkey creates a build of a pipeline whose step runs Weirkey's step.

The pipeline (`config.repository`, as `org/pipeline`) builds `config.ref` with a step that runs
`weirkey terraform run` after `terraform init`; see `examples/buildkite/pipeline.yml`. Weirkey
passes `WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE` as build environment variables.
Its token is a Buildkite API access token with the write_builds scope for the pipeline's
organization.
"""

import contextlib
import re
from typing import Any

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30.0
PIPELINE = re.compile(r"^[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9_-]*$")


class Buildkite(CiRunner):
    name = "buildkite"
    setup = "WEIRKEY_BUILDKITE_TOKEN and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        token: str | None,
        url: str,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._token = token
        self._url = url.rstrip("/")
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._token)

    def describe(self, grant: Grant) -> dict[str, Any]:
        described = super().describe(grant)
        if not PIPELINE.match(described["repository"]):
            raise InvalidInputError(
                f"{grant.system_name} needs config.repository as the Buildkite organization and "
                "pipeline slugs, like acme/infra"
            )
        return described

    def _send(
        self, repo: str, method: str, path: str, body: dict[str, Any] | None = None
    ) -> httpx.Response:
        org, pipeline = repo.split("/")
        headers = {"Authorization": f"Bearer {self._token or ''}"}
        url = f"{self._url}/v2/organizations/{org}/pipelines/{pipeline}/builds{path}"
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.request(method, url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Buildkite request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        repo, ref = plan["repository"], plan["ref"]
        body = {
            "commit": "HEAD",
            "branch": ref,
            "message": f"Weirkey run {run_id}",
            "env": {
                "WEIRKEY_RUN_ID": run_id,
                "WEIRKEY_RUN_KEY": run_key,
                "WEIRKEY_WORKSPACE": plan["workspace"],
            },
        }
        resp = self._send(repo, "POST", "", body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Buildkite refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Buildkite has no pipeline {repo}")
        if resp.status_code != 201:
            raise ExecutorError(
                f"Buildkite didn't create a build on {ref} ({resp.status_code}): {_message(resp)}"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("number"), int):
            raise ExecutorError("Buildkite created a build but didn't say which")
        url = doc.get("web_url")
        return {"id": doc["number"], "url": url if isinstance(url, str) else None}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the build can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._send(plan["repository"], "PUT", f"/{int(pipeline['id'])}/cancel")


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
