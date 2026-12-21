import json
import re
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from tests.conftest import auth
from tests.test_atlantis import (
    FAKE_TERRAFORM,
    RUNNER_TOKEN,
    _Step,
    events,
    replay_the_dispatched_key,
)
from tests.test_atlantis import settings as settings  # noqa: F401
from tests.test_circleci import NOT_CIRCLECI
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.codebuild import CodeBuild
from weirkey_server.terraform.pipeline import Runs

CONFIG = {
    "runner": "aws-codebuild",
    "project": "weirkey-infra",
    "region": "us-east-1",
    "workspace": "live/pay",
}
BUILD = "weirkey-infra:0f5e2a3c-7b1d-4e6f-9a8b-1c2d3e4f5a6b"
ARN = f"arn:aws:codebuild:us-east-1:123456789012:build/{BUILD}"
RESULT_URL = (
    "https://us-east-1.console.aws.amazon.com/codesuite/codebuild/123456789012/projects/"
    "weirkey-infra/build/weirkey-infra%3A0f5e2a3c-7b1d-4e6f-9a8b-1c2d3e4f5a6b/?region=us-east-1"
)
STEP_URL = "https://us-east-1.console.aws.amazon.com/codesuite/codebuild/projects/weirkey-infra"
# Set by other CI systems, where these tests may run; the step must read CodeBuild's variables.
NOT_CODEBUILD = {**NOT_CIRCLECI, **dict.fromkeys(["CIRCLE_BRANCH", "CIRCLE_SHA1"])}


class FakeCodeBuild:
    """CodeBuild running the project's buildspec, which runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.regions: list[str] = []
        self.branch = "main"
        self.idle = False
        self.error: Exception | None = None
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_CODEBUILD,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "CODEBUILD_RESOLVED_SOURCE_VERSION": "abc123",
            "CODEBUILD_BUILD_URL": STEP_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def __call__(self, region: str) -> "FakeCodeBuild":
        self.regions.append(region)
        return self

    def step(self, variables: dict[str, str]) -> int:
        env = {**self.env, **variables, "CODEBUILD_SOURCE_VERSION": self.branch}
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def start_build(self, **kw: Any) -> dict[str, Any]:
        assert kw["projectName"] == "weirkey-infra" and kw["sourceVersion"] == "main"
        assert set(kw) == {
            "projectName",
            "sourceVersion",
            "environmentVariablesOverride",
            "idempotencyToken",
        }
        overrides = kw["environmentVariablesOverride"]
        assert {v["type"] for v in overrides} == {"PLAINTEXT"}
        variables = {v["name"]: v["value"] for v in overrides}
        assert kw["idempotencyToken"] == variables["WEIRKEY_RUN_ID"]
        assert variables["WEIRKEY_WORKSPACE"] == "live/pay"
        self.calls.append("start")
        if self.error:
            raise self.error
        if not self.idle:
            self.step(variables)
        return {"build": {"id": BUILD, "arn": ARN, "buildStatus": "IN_PROGRESS"}}

    def stop_build(self, **kw: Any) -> dict[str, Any]:
        assert kw == {"id": BUILD}
        self.calls.append("stop")
        return {"build": {"id": BUILD, "buildStatus": "STOPPED"}}


def _error(code: str, message: str = "") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "StartBuild")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeCodeBuild:  # type: ignore[no-untyped-def]
    f = FakeCodeBuild(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    codebuild = CodeBuild(runs, client=f, ready=lambda: True)
    app.state.executors = {"terraform": TerraformExecutor({"aws-codebuild": codebuild})}
    return f


@pytest.fixture
def ask(client: TestClient, make_actor):  # type: ignore[no-untyped-def]
    system = client.post(
        "/v1/systems",
        json={"name": "infra", "kind": "terraform", "environment": "staging", "config": CONFIG},
    ).json()
    dev, lead = make_actor("dev"), make_actor("lead")

    def _ask(action: str = "terraform.apply") -> str:
        scope = {"action": action, "resources": ["aws_instance.web"], "duration_seconds": 900}
        rid: str = client.post(
            "/v1/requests",
            json={"system_id": system["id"], "scope": scope},
            headers=auth(dev["token"]),
        ).json()["id"]
        r = client.post(
            f"/v1/requests/{rid}/approvals",
            json={"verdict": "approve"},
            headers=auth(lead["token"]),
        )
        assert r.json()["status"] == "approved", r.text
        return rid

    def _execute(rid: str) -> Any:
        return client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))

    _ask.execute = _execute  # type: ignore[attr-defined]
    return _ask


def test_apply_runs_only_the_checked_targeted_plan(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert fake.calls == ["start"] and set(fake.regions) == {"us-east-1"}
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == RESULT_URL
    assert result["repository"] == "us-east-1/weirkey-infra"
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == STEP_URL and planned["payload"]["commit"] == "abc123"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and "stop" not in fake.calls


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_instance.web", "change": {"actions": ["delete", "create"]}}]
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "apply" not in fake.terraform_calls()


def test_a_build_that_never_plans_is_stopped(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["start", "stop"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["start", "stop"]


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        (_error("ResourceNotFoundException"), "CodeBuild has no project us-east-1/weirkey-infra"),
        (_error("AccessDeniedException"), "AWS refused Weirkey's credentials"),
        (_error("AccountLimitExceededException", "too many"), "(AccountLimitExceededException)"),
        (EndpointConnectionError(endpoint_url="https://x"), "EndpointConnectionError"),
    ],
)
def test_build_errors_free_the_workspace(client, fake, ask, error, detail) -> None:  # type: ignore[no-untyped-def]
    fake.error = error
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    fake.error = None
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_aws_credentials() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"aws-codebuild": CodeBuild(None, ready=lambda: False)})
    with pytest.raises(ExecutorError, match="AWS credentials"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "config",
    [
        {"project": None},
        {"project": "a"},
        {"project": "weirkey/infra"},
        {"project": "-infra"},
        {"region": None},
        {"region": "us-east"},
        {"region": "https://evil.example.com"},
        {"ref": ""},
    ],
)
def test_config_is_checked(config: dict[str, str]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"aws-codebuild": CodeBuild(None, ready=lambda: True)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_buildspec() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/aws-codebuild/buildspec.yml").read_text())
    assert "variables" not in doc["env"], "a start-build override would replace them"
    assert list(doc["env"]["secrets-manager"]) == ["WEIRKEY_RUNNER_TOKEN"]
    assert float(doc["phases"]["install"]["runtime-versions"]["python"]) >= 3.12
    (script,) = doc["phases"]["build"]["commands"]
    lines = [line.strip() for line in script.splitlines()]
    assert any(line.endswith(HASHED_INSTALL) for line in lines), "install hashed pins"
    assert any("-m venv --clear " in line for line in lines), "fresh venv"
    assert "weirkey==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(r"WEIRKEY_API_URL=https://\S+ /tmp/weirkey/bin/weirkey terraform run", last)
    # The script's own checks match what Weirkey sends.
    ws = re.search(r"grep -Eqx '(\\\.\|[^']+)'", script)
    assert ws is not None
    pattern = re.compile(ws.group(1))
    for name in ["live/pay", "teams/aws_net.v2", "."]:
        assert pattern.fullmatch(name) and WORKSPACE.match(name)
    assert not pattern.fullmatch("/etc")


def test_a_replayed_dispatch_key_fails_the_run(client, fake, ask, app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The key the build was started with only claims the run once: replayed, it fails the run.
    replayed = replay_the_dispatched_key(monkeypatch, app)
    r = ask.execute(ask())
    assert replayed == [404, 404]
    assert r.status_code == 502 and "second step" in r.json()["detail"]
    assert "apply" not in fake.terraform_calls()
