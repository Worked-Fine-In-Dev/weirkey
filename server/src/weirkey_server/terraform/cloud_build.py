"""Google Cloud Build: Weirkey runs a manual trigger whose build config runs Weirkey's step.

The trigger (`config.trigger` in `config.project`, `config.location`) builds `config.ref` with a
config that runs `weirkey terraform run` after `terraform init`; see
`examples/google-cloud-build/cloudbuild.yaml`. Weirkey passes the `_WEIRKEY_RUN_ID`,
`_WEIRKEY_RUN_KEY` and `_WEIRKEY_WORKSPACE` substitutions. It signs in with Google's Application
Default Credentials (GKE Workload Identity, an attached service account or
GOOGLE_APPLICATION_CREDENTIALS), which may run and cancel the project's builds.
"""

import contextlib
import re
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import google.auth
import httpx
import urllib3
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.auth.transport.urllib3 import Request

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30.0
API = "https://cloudbuild.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"
PROJECT = re.compile(r"^(?:[a-z0-9.-]+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$")
LOCATION = re.compile(r"^(?:global|[a-z]+-[a-z]+\d{1,2})$")
TRIGGER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
BRANCH = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./-]{0,254}$")
BUILD = re.compile(r"^[0-9a-f-]{36}$")


class _DefaultCredentials:
    """Google's Application Default Credentials, refreshed when they expire."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._creds: Any = None

    def _load(self) -> Any:
        if self._creds is None:
            self._creds, _ = google.auth.default(scopes=[SCOPE])
        return self._creds

    def ready(self) -> bool:
        try:
            with self._lock:
                self._load()
        except DefaultCredentialsError:
            return False
        return True

    def __call__(self) -> str:
        with self._lock:
            creds = self._load()
            if not creds.valid:
                http = urllib3.PoolManager(timeout=TIMEOUT)
                creds.refresh(Request(http))  # type: ignore[no-untyped-call]
            return str(creds.token)


class CloudBuild(CiRunner):
    name = "google-cloud-build"
    setup = "Google credentials (such as Workload Identity) and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        runs: Runs | None,
        token: Callable[[], str] | None = None,
        ready: Callable[[], bool] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(runs)
        adc = _DefaultCredentials()
        self._token = token or adc
        self._ready_check = ready or adc.ready
        self._transport = transport

    def _ready(self) -> bool:
        return self._ready_check()

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        project, location = cfg.get("project"), cfg.get("location", "global")
        trigger, ref = cfg.get("trigger"), cfg.get("ref", "main")
        if not isinstance(project, str) or not PROJECT.match(project):
            raise InvalidInputError(
                f"{grant.system_name} needs config.project, the Google project ID"
            )
        if not isinstance(location, str) or not LOCATION.match(location):
            raise InvalidInputError(
                f"{grant.system_name} has an invalid config.location, like global or us-central1"
            )
        if not isinstance(trigger, str) or not TRIGGER.match(trigger):
            raise InvalidInputError(f"{grant.system_name} needs config.trigger, the trigger's ID")
        if not isinstance(ref, str) or not BRANCH.match(ref):
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        return {"repository": f"{project}/{location}/{trigger}", "ref": ref}

    def _send(self, path: str, body: dict[str, Any]) -> httpx.Response:
        try:
            token = self._token()
        except GoogleAuthError as exc:
            raise ExecutorError(f"Google credentials failed: {type(exc).__name__}") from None
        try:
            with httpx.Client(timeout=TIMEOUT, transport=self._transport) as http:
                return http.post(
                    f"{API}/{path}", json=body, headers={"Authorization": f"Bearer {token}"}
                )
        except httpx.HTTPError as exc:
            raise ExecutorError(f"Cloud Build request failed: {type(exc).__name__}") from None

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        project, location, trigger = plan["repository"].split("/")
        body = {
            "projectId": project,
            "triggerId": trigger,
            "source": {
                "branchName": plan["ref"],
                "substitutions": {
                    "_WEIRKEY_RUN_ID": run_id,
                    "_WEIRKEY_RUN_KEY": run_key,
                    "_WEIRKEY_WORKSPACE": plan["workspace"],
                },
            },
        }
        path = f"projects/{project}/locations/{location}/triggers/{quote(trigger)}:run"
        resp = self._send(path, body)
        if resp.status_code in (401, 403):
            raise ExecutorError(f"Google refused Weirkey's credentials ({resp.status_code})")
        if resp.status_code == 404:
            raise ExecutorError(f"Cloud Build has no trigger {plan['repository']}")
        if resp.status_code != 200:
            raise ExecutorError(
                f"Cloud Build didn't run the trigger on {plan['ref']} ({resp.status_code}): "
                f"{_message(resp)}"
            )
        try:
            build = resp.json()["metadata"]["build"]
        except (ValueError, KeyError, TypeError):
            build = None
        if not isinstance(build, dict) or not BUILD.match(str(build.get("id"))):
            raise ExecutorError("Cloud Build started a build but didn't say which")
        url = build.get("logUrl")
        return {"id": build["id"], "url": url if isinstance(url, str) else None}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the build can no longer apply anyway.
        project, location, _ = plan["repository"].split("/")
        name = f"projects/{project}/locations/{location}/builds/{pipeline['id']}"
        with contextlib.suppress(ExecutorError):
            self._send(f"{name}:cancel", {"name": name, "projectId": project, "id": pipeline["id"]})


def _message(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"]["message"])[:300]
    except (ValueError, KeyError, TypeError):
        return resp.text[:300]
