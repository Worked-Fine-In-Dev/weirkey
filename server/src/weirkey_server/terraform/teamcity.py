"""TeamCity: Weirkey queues a build of a configuration whose step runs Weirkey's step.

The build configuration (its ID in `config.build_configuration`) builds `config.ref` with a step
that runs `weirkey terraform run` after `terraform init`; see `examples/teamcity/`. Weirkey passes
`WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE` as `env.` build parameters. Its token is
an access token of a TeamCity user who may run that configuration's builds.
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
BUILD_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,224}$")
BRANCH = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}$")
CANCEL = {"comment": "Weirkey closed the run before its apply", "readdIntoQueue": False}


class TeamCity(CiRunner):
    name = "teamcity"
    setup = "WEIRKEY_TEAMCITY_URL, WEIRKEY_TEAMCITY_TOKEN and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        token: str | None,
        url: str | None,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._token = token
        self._url = (url or "").rstrip("/")
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._token and self._url)

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        build_type, ref = cfg.get("build_configuration"), cfg.get("ref", "main")
        if not isinstance(build_type, str) or not BUILD_TYPE.match(build_type):
            raise InvalidInputError(
                f"{grant.system_name} needs config.build_configuration, the TeamCity build "
                "configuration ID, like Infra_Weirkey"
            )
        if not isinstance(ref, str) or not BRANCH.match(ref):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        return {"repository": build_type, "ref": ref}

    def _send(self, path: str, body: dict[str, Any]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._token or ''}", "Accept": "application/json"}
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.post(f"{self._url}/app/rest/{path}", json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"TeamCity request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        build_type, ref = plan["repository"], plan["ref"]
        body = {
            "buildType": {"id": build_type},
            "branchName": ref,
            "personal": False,
            "comment": {"text": f"Weirkey run {run_id}"},
            "properties": {
                "property": [
                    {"name": "env.WEIRKEY_RUN_ID", "value": run_id},
                    # A password parameter, which TeamCity hides in the build's UI, API and log.
                    {
                        "name": "env.WEIRKEY_RUN_KEY",
                        "value": run_key,
                        "type": {"rawValue": "password"},
                    },
                    {"name": "env.WEIRKEY_WORKSPACE", "value": plan["workspace"]},
                ]
            },
        }
        resp = self._send("buildQueue", body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"TeamCity refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"TeamCity has no build configuration {build_type}")
        if resp.status_code != 200:
            raise ExecutorError(
                f"TeamCity didn't queue a build on {ref} ({resp.status_code}): {resp.text[:300]}"
            )
        try:
            doc = resp.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("id"), int):
            raise ExecutorError("TeamCity queued a build but didn't say which")
        url = doc.get("webUrl")
        return {"id": doc["id"], "url": url if isinstance(url, str) else None}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the build can no longer apply anyway. A queued
        # build and a started one are cancelled at different endpoints.
        build = int(pipeline["id"])
        for path in (f"buildQueue/id:{build}", f"builds/id:{build}"):
            with contextlib.suppress(ExecutorError):
                if self._send(path, CANCEL).status_code == 200:
                    return
