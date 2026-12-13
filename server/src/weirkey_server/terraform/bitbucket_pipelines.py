"""Bitbucket Pipelines: Weirkey runs a custom pipeline whose step runs Weirkey's step.

The repository's `bitbucket-pipelines.yml` on `config.ref` declares the custom pipeline `weirkey`
with the `WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE` variables, and a step that runs
`weirkey terraform run` after `terraform init`; see
`examples/bitbucket-pipelines/bitbucket-pipelines.yml`. Weirkey's token (a repository, project or
workspace access token, or an Atlassian API token with its account's email) needs the
`pipeline:write` scope.
"""

import base64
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
WEB = "https://bitbucket.org"
PIPELINE = "weirkey"
REPOSITORY = re.compile(r"^[A-Za-z0-9_-]+/(?!\.+$)[A-Za-z0-9_.-]+$")


class BitbucketPipelines(CiRunner):
    name = "bitbucket-pipelines"
    setup = "WEIRKEY_BITBUCKET_TOKEN and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        token: str | None,
        user: str | None,
        api_url: str,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._token, self._user = token, user
        self._api = api_url.rstrip("/")
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._token)

    def _locks(self, plan: dict[str, Any]) -> tuple[str, ...]:
        # Bitbucket pauses a second deployment to the weirkey environment until someone resumes
        # it by hand, so a second run in the repository would wait out its window: refuse it.
        return (plan["repository"],)

    def describe(self, grant: Grant) -> dict[str, Any]:
        described = super().describe(grant)
        if not REPOSITORY.match(described["repository"]):
            raise InvalidInputError(
                f"{grant.system_name} needs config.repository as workspace/repo_slug"
            )
        return described

    def _headers(self) -> dict[str, str]:
        token = self._token or ""
        # An Atlassian API token goes in Basic auth with its account's email; access tokens are
        # bearer tokens.
        if self._user:
            basic = base64.b64encode(f"{self._user}:{token}".encode()).decode()
            return {"Authorization": f"Basic {basic}"}
        return {"Authorization": f"Bearer {token}"}

    def _post(self, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.post(f"{self._api}{path}", json=body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Bitbucket request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        body = {
            "target": {
                "type": "pipeline_ref_target",
                "ref_type": "branch",
                "ref_name": plan["ref"],
                "selector": {"type": "custom", "pattern": PIPELINE},
            },
            "variables": [
                {"key": "WEIRKEY_RUN_ID", "value": run_id},
                {"key": "WEIRKEY_RUN_KEY", "value": run_key, "secured": True},
                {"key": "WEIRKEY_WORKSPACE", "value": plan["workspace"]},
            ],
        }
        resp = self._post(f"/repositories/{plan['repository']}/pipelines/", body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Bitbucket refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Bitbucket has no repository {plan['repository']}")
        if not resp.is_success:
            raise ExecutorError(
                f"Bitbucket didn't run the pipeline on {plan['ref']} ({resp.status_code}): "
                f"{_message(resp)}; bitbucket-pipelines.yml needs the custom pipeline {PIPELINE}"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("uuid"), str):
            raise ExecutorError("Bitbucket started a pipeline but didn't say which")
        number = doc.get("build_number")
        url = None
        if isinstance(number, int):
            url = f"{WEB}/{plan['repository']}/pipelines/results/{number}"
        return {"id": doc["uuid"], "url": url}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        uuid = quote(str(pipeline["id"]), safe="")
        # Best effort: Weirkey closed the run, so the pipeline can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._post(f"/repositories/{plan['repository']}/pipelines/{uuid}/stopPipeline")


def _message(resp: httpx.Response) -> str:
    try:
        error = resp.json().get("error") or {}
        return str(error.get("message") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
