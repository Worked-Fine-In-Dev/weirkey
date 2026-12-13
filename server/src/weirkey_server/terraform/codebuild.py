"""AWS CodeBuild: Weirkey starts a build of a project whose buildspec runs Weirkey's step.

The project (`config.project` in `config.region`) builds `config.ref` with a buildspec that runs
`weirkey terraform run` after `terraform init`; see `examples/aws-codebuild/buildspec.yml`.
Weirkey passes `WEIRKEY_RUN_ID`, `WEIRKEY_RUN_KEY` and `WEIRKEY_WORKSPACE` as environment variable
overrides. It signs
in with AWS's default credentials (IRSA, EKS Pod Identity, an instance role or the usual
variables), which need `codebuild:StartBuild` and `codebuild:StopBuild` on that project.
"""

import contextlib
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from botocore.session import get_session

from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.terraform.ci import CiRunner
from weirkey_server.terraform.pipeline import Runs

TIMEOUT = 30
PROJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,254}$")
REGION = re.compile(r"^[a-z]{2}(?:-[a-z]+)+-\d{1,2}$")
ARN = re.compile(r"^arn:aws[a-z-]*:codebuild:[^:]+:(\d{12}):build/")

Client = Any
ClientFactory = Callable[[str], Client]


def _client(region: str) -> Client:
    config = Config(connect_timeout=TIMEOUT, read_timeout=TIMEOUT, retries={"mode": "standard"})
    return get_session().create_client("codebuild", region_name=region, config=config)


def _has_credentials() -> bool:
    try:
        return get_session().get_credentials() is not None
    except BotoCoreError:
        return False


class CodeBuild(CiRunner):
    name = "aws-codebuild"
    setup = "AWS credentials (such as IRSA) and WEIRKEY_RUNNER_TOKEN"

    def __init__(
        self,
        runs: Runs | None,
        client: ClientFactory = _client,
        ready: Callable[[], bool] = _has_credentials,
    ) -> None:
        super().__init__(runs)
        self._client, self._ready_check = client, ready

    def _ready(self) -> bool:
        return self._ready_check()

    def describe(self, grant: Grant) -> dict[str, Any]:
        cfg = grant.system_config
        project, region, ref = cfg.get("project"), cfg.get("region"), cfg.get("ref", "main")
        if not isinstance(project, str) or not PROJECT.match(project):
            raise InvalidInputError(
                f"{grant.system_name} needs config.project, the CodeBuild project"
            )
        if not isinstance(region, str) or not REGION.match(region):
            raise InvalidInputError(f"{grant.system_name} needs config.region, like us-east-1")
        if not isinstance(ref, str) or not ref or len(ref) > 255:
            raise InvalidInputError(f"{grant.system_name} has an invalid config.ref")
        return {"repository": f"{region}/{project}", "ref": ref}

    def _call(self, plan: dict[str, Any], op: str, **kw: Any) -> dict[str, Any]:
        region = plan["repository"].split("/")[0]
        try:
            result: dict[str, Any] = getattr(self._client(region), op)(**kw)
        except ClientError as exc:
            error = exc.response.get("Error", {})
            code, message = error.get("Code", "Error"), str(error.get("Message", ""))[:300]
            if code == "ResourceNotFoundException":
                raise ExecutorError(f"CodeBuild has no project {plan['repository']}") from None
            if code in ("AccessDeniedException", "UnrecognizedClientException"):
                raise ExecutorError(f"AWS refused Weirkey's credentials ({code})") from None
            raise ExecutorError(f"CodeBuild refused the build ({code}): {message}") from None
        except BotoCoreError as exc:
            raise ExecutorError(f"CodeBuild request failed: {type(exc).__name__}") from None
        return result

    def _start(self, plan: dict[str, Any], run_id: str, run_key: str) -> dict[str, Any]:
        project = plan["repository"].split("/", 1)[1]
        build = self._call(
            plan,
            "start_build",
            projectName=project,
            sourceVersion=plan["ref"],
            # botocore retries a timed-out request; this keeps it from starting a second build.
            idempotencyToken=run_id,
            environmentVariablesOverride=[
                {"name": "WEIRKEY_RUN_ID", "value": run_id, "type": "PLAINTEXT"},
                {"name": "WEIRKEY_RUN_KEY", "value": run_key, "type": "PLAINTEXT"},
                {"name": "WEIRKEY_WORKSPACE", "value": plan["workspace"], "type": "PLAINTEXT"},
            ],
        ).get("build")
        if not isinstance(build, dict) or not isinstance(build.get("id"), str):
            raise ExecutorError("CodeBuild started a build but didn't say which")
        return {"id": build["id"], "url": _url(plan, build)}

    def _cancel(self, plan: dict[str, Any], pipeline: dict[str, Any]) -> None:
        # Best effort: Weirkey closed the run, so the build can no longer apply anyway.
        with contextlib.suppress(ExecutorError):
            self._call(plan, "stop_build", id=pipeline["id"])


def _url(plan: dict[str, Any], build: dict[str, Any]) -> str | None:
    region, project = plan["repository"].split("/", 1)
    account = ARN.match(str(build.get("arn", "")))
    if not account:
        return None
    return (
        f"https://{region}.console.aws.amazon.com/codesuite/codebuild/{account.group(1)}"
        f"/projects/{project}/build/{quote(build['id'], safe='')}/?region={region}"
    )
