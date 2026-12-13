"""Harness: Weirkey executes a CI pipeline whose step runs Weirkey's step.

The pipeline (`config.pipeline` in `config.org`/`config.project` of `config.account`) builds its
codebase at `config.ref` with a Run step that runs `weirkey terraform run` after `terraform init`;
see `examples/harness/pipeline.yaml`. Weirkey passes the codebase branch and the pipeline variables
`weirkey_run_id`, `weirkey_run_key` and `weirkey_workspace` as runtime inputs. Its token is a
Harness API key token that may execute the pipeline.
"""

import contextlib
import json
import re
from typing import Any

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs
from weirkey_server.terraform.tekton import BRANCH

TIMEOUT = 30.0
ACCOUNT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
EXECUTION = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class Harness(CiRunner):
    name = "harness"
    setup = "WEIRKEY_HARNESS_TOKEN and WEIRKEY_RUNNER_TOKEN"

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
        account, ref = cfg.get("account"), cfg.get("ref", "main")
        if not isinstance(account, str) or not ACCOUNT.match(account):
            raise InvalidInputError(f"{grant.system_name} needs config.account, the account ID")
        ids = [cfg.get(k) for k in ("org", "project", "pipeline")]
        if not all(isinstance(i, str) and IDENTIFIER.match(i) for i in ids):
            raise InvalidInputError(
                f"{grant.system_name} needs config.org, config.project and config.pipeline "
                "as Harness identifiers"
            )
        if not isinstance(ref, str) or not BRANCH.match(ref):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        # The lock's key, with the account: identifiers are unique only within one.
        return {"repository": "/".join([account, *map(str, ids)]), "account": account, "ref": ref}

    def _send(
        self,
        plan: dict[str, Any],
        method: str,
        path: str,
        content: str | None = None,
        **params: str,
    ) -> httpx.Response:
        account, org, project, _ = plan["repository"].split("/")
        query = {
            "accountIdentifier": account,
            "orgIdentifier": org,
            "projectIdentifier": project,
            **params,
        }
        headers = {"x-api-key": self._token or "", "Accept": "application/json"}
        if content is not None:
            headers["Content-Type"] = "application/yaml"
        url = f"{self._url}/pipeline/api/pipeline/execute{path}"
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.request(method, url, params=query, headers=headers, content=content)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Harness request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        account, org, project, pipeline = plan["repository"].split("/")
        ref = plan["ref"]
        inputs = {
            "pipeline": {
                "identifier": pipeline,
                "properties": {
                    "ci": {"codebase": {"build": {"type": "branch", "spec": {"branch": ref}}}}
                },
                "variables": [
                    {"name": "weirkey_run_id", "type": "String", "value": run_id},
                    {"name": "weirkey_run_key", "type": "String", "value": run_key},
                    {"name": "weirkey_workspace", "type": "String", "value": plan["workspace"]},
                ],
            }
        }
        # JSON is YAML, so the runtime input YAML needs no YAML library.
        resp = self._send(
            plan,
            "POST",
            f"/{pipeline}",
            json.dumps(inputs),
            moduleType="CI",
            notesForPipelineExecution=f"Weirkey run {run_id}",
        )
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Harness refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Harness has no pipeline {org}/{project}/{pipeline}")
        if resp.status_code != 200:
            raise ExecutorError(
                f"Harness didn't execute the pipeline on {ref} ({resp.status_code}): "
                f"{_message(resp)}"
            )
        try:
            execution = resp.json()["data"]["planExecution"]["uuid"]
        except (ValueError, KeyError, TypeError):
            execution = None
        if not isinstance(execution, str) or not EXECUTION.match(execution):
            raise ExecutorError("Harness executed the pipeline but didn't say which execution")
        url = (
            f"{self._url}/ng/#/account/{account}/ci/orgs/{org}/projects/{project}"
            f"/pipelines/{pipeline}/executions/{execution}/pipeline"
        )
        return {"id": execution, "url": url}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the execution can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._send(plan, "PUT", f"/interrupt/{pipeline['id']}", interruptType="AbortAll")


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
