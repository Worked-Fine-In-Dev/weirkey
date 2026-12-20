"""Azure DevOps Pipelines: Weirkey runs a pipeline whose job runs Weirkey's step.

The pipeline (`config.pipeline`, its numeric ID) declares the `weirkey_run`, `weirkey_run_key` and
`workspace` runtime parameters and runs `weirkey terraform run` after `terraform init`; see
`examples/azure-devops/weirkey.azure-pipelines.yml`. Weirkey's token (a personal access token,
or a service principal's Entra token) needs the Build "Read & execute" scope.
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
API_VERSION = "7.1"
ORGANIZATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,49}$")
# Azure DevOps project names can hold spaces but none of these, and can't start with _ or .
PROJECT = re.compile(r"^(?![_.])[^\\/:*?\"<>|;#$*{},+=\[\]\x00-\x1f]{1,64}(?<![.])$")


class AzureDevOps(CiRunner):
    name = "azure-devops"
    setup = "WEIRKEY_AZURE_DEVOPS_TOKEN and WEIRKEY_RUNNER_TOKEN"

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
        cfg = grant.system_config
        org, project, pipeline = cfg.get("organization"), cfg.get("project"), cfg.get("pipeline")
        ref = cfg.get("ref", "main")
        if not isinstance(org, str) or not ORGANIZATION.match(org):
            raise InvalidInputError(f"{grant.system_name} needs config.organization, like acme")
        if not isinstance(project, str) or not PROJECT.match(project):
            raise InvalidInputError(f"{grant.system_name} needs config.project, like Platform")
        if not isinstance(pipeline, int) or isinstance(pipeline, bool) or pipeline < 1:
            raise InvalidInputError(f"{grant.system_name} needs config.pipeline, its numeric ID")
        if not isinstance(ref, str) or not ref or len(ref) > 255:
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        # The step reports the branch's short name, so that's what the run is bound to.
        return {
            "repository": f"{org}/{project}",
            "pipeline": pipeline,
            "ref": ref.removeprefix("refs/heads/"),
        }

    def _headers(self) -> dict[str, str]:
        token = self._token or ""
        # A personal access token goes in Basic auth; an Entra token (a JWT) as a bearer token.
        if token.count(".") == 2:
            return {"Authorization": f"Bearer {token}"}
        return {"Authorization": "Basic " + base64.b64encode(f":{token}".encode()).decode()}

    def _project(self, plan: dict[str, Any]) -> str:
        org, project = plan["repository"].split("/", 1)
        return f"{self._url}/{quote(org, safe='')}/{quote(project, safe='')}/_apis"

    def _send(self, method: str, url: str, body: dict[str, Any]) -> httpx.Response:
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.request(
                    method,
                    url,
                    params={"api-version": API_VERSION},
                    json=body,
                    headers=self._headers(),
                )
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Azure DevOps request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        body = {
            "resources": {"repositories": {"self": {"refName": f"refs/heads/{plan['ref']}"}}},
            "templateParameters": {"weirkey_run": run_id, "workspace": plan["workspace"]},
            # A secret variable, not a parameter, which the run's page and API would show.
            "variables": {"weirkey_run_key": {"value": run_key, "isSecret": True}},
        }
        url = f"{self._project(plan)}/pipelines/{int(plan['pipeline'])}/runs"
        resp = self._send("POST", url, body)
        # A bad token can get a 203 sign-in page rather than a 401.
        if resp.status_code in (203, 401, 403):
            raise ExecutorError(f"Azure DevOps refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(
                f"Azure DevOps has no pipeline {plan['pipeline']} in {plan['repository']}"
            )
        if not resp.is_success:
            raise ExecutorError(
                f"Azure DevOps didn't run the pipeline on {plan['ref']} ({resp.status_code}): "
                f"{_message(resp)}; it needs the weirkey_run and workspace parameters and the "
                "weirkey_run_key variable, settable at queue time"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int):
            raise ExecutorError("Azure DevOps started a run but didn't say which")
        web = (doc.get("_links") or {}).get("web") or {}
        return {"id": doc["id"], "url": web.get("href") if isinstance(web, dict) else None}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # A pipeline run is a build of the same ID. Best effort: Weirkey closed the run, so the
        # pipeline can no longer apply anyway.
        url = f"{self._project(plan)}/build/builds/{int(pipeline['id'])}"
        with contextlib.suppress(ExecutorError):
            self._send("PATCH", url, {"status": "cancelling"})


def _message(resp: httpx.Response) -> str:
    try:
        doc = resp.json()
        return str(doc.get("message") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
