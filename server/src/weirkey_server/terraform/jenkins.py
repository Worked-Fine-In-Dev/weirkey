"""Jenkins: Weirkey builds a Pipeline job whose Jenkinsfile runs Weirkey's step.

The job (`config.job`, its full name such as `infra/weirkey`) takes the `weirkey_run` and
`weirkey_workspace` string parameters and the `weirkey_run_key` password parameter (Jenkins would
mix up `workspace` with `WORKSPACE`) and runs `weirkey terraform run` after `terraform init`; see
`examples/jenkins/Jenkinsfile`. Weirkey signs in with a Jenkins user's API token, which needs
Job/Build, Job/Cancel and Job/Read on that job.
"""

import base64
import contextlib
import re
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30.0
SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .-]{0,99}$")
QUEUE = re.compile(r"/queue/item/(\d+)/?$")
# Weirkey looks this far back for a build to stop when Jenkins no longer lists its queue item.
RECENT = 50


class Jenkins(CiRunner):
    name = "jenkins"
    setup = (
        "WEIRKEY_JENKINS_URL, WEIRKEY_JENKINS_USER, WEIRKEY_JENKINS_TOKEN and WEIRKEY_RUNNER_TOKEN"
    )

    def __init__(
        self,
        url: str | None,
        user: str | None,
        token: str | None,
        runs: Runs | None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        self._url = (url or "").rstrip("/")
        self._user = user
        self._token = token
        self._transport = transport

    def _ready(self) -> bool:
        return bool(self._url and self._user and self._token)

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        job, ref = cfg.get("job"), cfg.get("ref", "main")
        parts = job.split("/") if isinstance(job, str) else []
        if not parts or not all(SEGMENT.match(p) and p.strip(".") for p in parts):
            raise InvalidInputError(f"{grant.system_name} needs config.job, like infra/weirkey")
        if not isinstance(ref, str) or not ref or len(ref) > 255:
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        return {"repository": job, "ref": ref}

    def _job(self, plan: dict[str, Any]) -> str:
        parts = plan["repository"].split("/")
        return self._url + "".join(f"/job/{quote(p, safe='')}" for p in parts)

    def _send(self, method: str, url: str, **kw: Any) -> httpx.Response:
        basic = base64.b64encode(f"{self._user}:{self._token}".encode()).decode()
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.request(method, url, headers={"Authorization": f"Basic {basic}"}, **kw)
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Jenkins request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        params = {
            "weirkey_run": run_id,
            "weirkey_run_key": run_key,
            "weirkey_workspace": plan["workspace"],
        }
        resp = self._send("POST", f"{self._job(plan)}/buildWithParameters", data=params)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Jenkins refused the token ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Jenkins has no job {plan['repository']}")
        if not resp.is_success:
            raise ExecutorError(
                f"Jenkins didn't build {plan['repository']} ({resp.status_code}); "
                "it needs the weirkey_run, weirkey_run_key and weirkey_workspace parameters"
            )
        queued = QUEUE.search(urlsplit(resp.headers.get("location", "")).path)
        return {"run": run_id, "queue": int(queued.group(1)) if queued else None}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the pipeline can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            if pipeline.get("queue") is not None:
                queue = {"id": pipeline["queue"]}
                self._send("POST", f"{self._url}/queue/cancelItem", params=queue)
            # Jenkins forgets queue items soon after they start, so find the build by its run.
            tree = f"builds[number,building,actions[parameters[name,value]]]{{0,{RECENT}}}"
            resp = self._send("GET", f"{self._job(plan)}/api/json", params={"tree": tree})
            for build in _builds(resp):
                if build.get("building") and _param(build, "weirkey_run") == pipeline["run"]:
                    self._send("POST", f"{self._job(plan)}/{int(build['number'])}/stop")


def _builds(resp: httpx.Response) -> list[dict[str, Any]]:
    try:
        builds = resp.json().get("builds") if resp.is_success else None
    except (ValueError, AttributeError):
        return []
    return [b for b in builds if isinstance(b, dict)] if isinstance(builds, list) else []


def _param(build: dict[str, Any], name: str) -> Any:
    for action in build.get("actions") or []:
        for p in (action or {}).get("parameters") or []:
            if isinstance(p, dict) and p.get("name") == name:
                return p.get("value")
    return None
