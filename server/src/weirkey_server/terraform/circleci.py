"""CircleCI: Weirkey triggers a pipeline whose `weirkey` workflow runs Weirkey's step.

The project's config on `config.ref` declares the `weirkey_run`, `weirkey_run_key` and `workspace`
pipeline parameters and a job that runs `weirkey terraform run` after `terraform init`; see
`examples/circleci/config.yml`. Weirkey's token is a personal API token of a user who may trigger
the project's pipelines (CircleCI API v2 takes no project tokens).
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
CLOUD = "https://circleci.com"
# gh/org/repo and bb/org/repo, or circleci/<org id>/<project id> for GitHub App orgs. CircleCI's
# API can't trigger GitLab projects' pipelines.
PROJECT = re.compile(r"^(gh|github|bb|bitbucket|circleci)/[A-Za-z0-9_.-]+/(?!\.+$)[A-Za-z0-9_.-]+$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class CircleCi(CiRunner):
    name = "circleci"
    setup = "WEIRKEY_CIRCLECI_TOKEN and WEIRKEY_RUNNER_TOKEN"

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
        described = super().describe(grant)
        if not PROJECT.match(described["repository"]):
            raise InvalidInputError(
                f"{grant.system_name} needs config.repository as CircleCI's project slug, "
                "like gh/acme/infra"
            )
        definition = cfg.get("definition")
        if definition is not None and (
            not isinstance(definition, str) or not UUID.match(definition)
        ):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.definition")
        if definition is None and described["repository"].startswith("circleci/"):
            raise InvalidInputError(
                f"{grant.system_name} needs config.definition, the pipeline definition's ID"
            )
        return {**described, "definition": definition}

    def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        headers = {"Circle-Token": self._token or ""}
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.request(method, f"{self._url}/api/v2{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"CircleCI request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        slug, ref = plan["repository"], plan["ref"]
        parameters = {
            "weirkey_run": run_id,
            "weirkey_run_key": run_key,
            "workspace": plan["workspace"],
        }
        if plan.get("definition"):
            # GitHub App projects can only be triggered by pipeline definition.
            body: dict[str, Any] = {
                "definition_id": plan["definition"],
                "config": {"branch": ref},
                "checkout": {"branch": ref},
                "parameters": parameters,
            }
            resp = self._send("POST", f"/project/{slug}/pipeline/run", body)
        else:
            resp = self._send(
                "POST", f"/project/{slug}/pipeline", {"branch": ref, "parameters": parameters}
            )
        if resp.status_code in (401, 403):
            raise ExecutorError(f"CircleCI refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"CircleCI has no project {slug}")
        # 200 means CircleCI accepted the trigger but created no pipeline.
        if resp.status_code != 201:
            raise ExecutorError(
                f"CircleCI didn't start a pipeline on {ref} ({resp.status_code}): "
                f"{_message(resp)}; its config needs the weirkey_run, weirkey_run_key and "
                "workspace parameters"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), str):
            raise ExecutorError("CircleCI started a pipeline but didn't say which")
        number = doc.get("number")
        url = None
        if isinstance(number, int):
            web = "https://app.circleci.com" if self._url == CLOUD else self._url
            url = f"{web}/pipelines/{slug}/{number}"
        return {"id": doc["id"], "url": url}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # CircleCI cancels workflows, not pipelines. Best effort: Weirkey closed the run, so the
        # pipeline can no longer apply anyway.
        with contextlib.suppress(ExecutorError, ValueError, AttributeError, TypeError):
            resp = self._send("GET", f"/pipeline/{pipeline['id']}/workflow")
            for workflow in resp.json().get("items") or []:
                if UUID.match(str(workflow.get("id"))):
                    self._send("POST", f"/workflow/{workflow['id']}/cancel")


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get("message") or "")[:300]
    except (ValueError, AttributeError):
        return resp.text[:300]
