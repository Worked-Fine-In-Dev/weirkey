import json
import re
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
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
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.circleci import CircleCi
from weirkey_server.terraform.pipeline import Runs

URL = "https://circleci.com"
CONFIG = {"runner": "circleci", "repository": "gh/acme/infra", "workspace": "live/pay"}
PIPELINE = "5034460f-c7c4-4c43-9457-de07e2029e7b"
WORKFLOW = "fb3e2c3f-3f0e-4c6b-9d5a-1e9b0b7c1d2e"
DEFINITION = "2338d0ae-5541-4bbf-88a2-55e9f7281f80"
RESULT_URL = "https://app.circleci.com/pipelines/gh/acme/infra/61"
STEP_URL = "https://circleci.com/gh/acme/infra/88"
# Set by other CI systems, where these tests may run; the step must read CircleCI's variables.
NOT_CIRCLECI = dict.fromkeys(
    [
        "GITHUB_REF_NAME",
        "GITHUB_SHA",
        "CI_COMMIT_REF_NAME",
        "CI_COMMIT_SHA",
        "CI_JOB_URL",
        "HEAD_BRANCH_NAME",
        "HEAD_COMMIT",
        "BUILD_SOURCEBRANCH",
        "BUILD_SOURCEVERSION",
        "BRANCH_NAME",
        "GIT_COMMIT",
        "BUILD_URL",
        "BITBUCKET_BRANCH",
        "BITBUCKET_COMMIT",
        "BASE_REPO_OWNER",
    ]
)


class FakeCircleCi:
    """CircleCI running the weirkey workflow, whose job runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "main"
        self.idle = False
        self.status = 201
        self.definition: str | None = None
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_CIRCLECI,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "CIRCLE_SHA1": "abc123",
            "WEIRKEY_PIPELINE_URL": STEP_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, parameters: dict[str, str]) -> int:
        env = {
            **self.env,
            "WEIRKEY_RUN_ID": parameters["weirkey_run"],
            "WEIRKEY_RUN_KEY": parameters["weirkey_run_key"],
            "WEIRKEY_WORKSPACE": parameters["workspace"],
            "CIRCLE_BRANCH": self.branch,
        }
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["circle-token"] == "cc-token"
        path = req.url.path
        if path == f"/api/v2/pipeline/{PIPELINE}/workflow":
            return httpx.Response(200, json={"items": [{"id": WORKFLOW, "status": "running"}]})
        if path == f"/api/v2/workflow/{WORKFLOW}/cancel":
            self.calls.append("cancel")
            return httpx.Response(202, json={"message": "Accepted."})
        body = json.loads(req.content)
        if self.definition:
            assert path == "/api/v2/project/circleci/org/proj/pipeline/run"
            assert body["definition_id"] == self.definition
            assert body["config"] == body["checkout"] == {"branch": "main"}
        else:
            assert path == "/api/v2/project/gh/acme/infra/pipeline"
            assert body["branch"] == "main"
        parameters = body["parameters"]
        assert parameters["workspace"] == "live/pay"
        self.calls.append("trigger")
        if self.status != 201:
            return httpx.Response(self.status, json={"message": "Project not set up"})
        if not self.idle:
            self.step(parameters)
        return httpx.Response(201, json={"id": PIPELINE, "number": 61, "state": "created"})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeCircleCi:  # type: ignore[no-untyped-def]
    f = FakeCircleCi(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    circleci = CircleCi("cc-token", URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"circleci": circleci})}
    return f


@pytest.fixture
def ask(client: TestClient, make_actor):  # type: ignore[no-untyped-def]
    app_config = {**CONFIG, "repository": "circleci/org/proj", "definition": DEFINITION}
    for name, config in [("infra", CONFIG), ("infra-app", app_config)]:
        client.post(
            "/v1/systems",
            json={"name": name, "kind": "terraform", "environment": "staging", "config": config},
        )
    systems = {s["name"]: s for s in client.get("/v1/systems").json()}
    dev, lead = make_actor("dev"), make_actor("lead")

    def _ask(action: str = "terraform.apply", system: str = "infra") -> str:
        scope = {"action": action, "resources": ["aws_instance.web"], "duration_seconds": 900}
        rid: str = client.post(
            "/v1/requests",
            json={"system_id": systems[system]["id"], "scope": scope},
            headers=auth(dev["token"]),
        ).json()["id"]
        r = client.post(
            f"/v1/requests/{rid}/approvals",
            json={"verdict": "approve"},
            headers=auth(lead["token"]),
        )
        assert r.json()["status"] == "approved", r.text
        return rid

    def _execute(rid: str) -> httpx.Response:
        return client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))

    _ask.execute = _execute  # type: ignore[attr-defined]
    return _ask


def test_apply_runs_only_the_checked_targeted_plan(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert fake.calls == ["trigger"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == RESULT_URL
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == STEP_URL and planned["payload"]["commit"] == "abc123"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and "cancel" not in fake.calls


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_instance.web", "change": {"actions": ["delete", "create"]}}]
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "apply" not in fake.terraform_calls()


def test_a_pipeline_that_never_plans_is_stopped(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["trigger", "cancel"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["trigger", "cancel"]


def test_a_github_app_project_triggers_its_pipeline_definition(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.definition = DEFINITION
    r = ask.execute(ask(system="infra-app"))
    assert r.json()["status"] == "completed", r.text
    assert r.json()["execution"]["result"]["url"].endswith("/pipelines/circleci/org/proj/61")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "CircleCI refused the token (401)"),
        (404, "CircleCI has no project gh/acme/infra"),
        (
            400,
            "Project not set up; its config needs the weirkey_run, weirkey_run_key and workspace "
            "parameters",
        ),
        (200, "CircleCI didn't start a pipeline on main (200)"),
    ],
)
def test_pipeline_errors_free_the_workspace(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 201
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"circleci": CircleCi(None, URL, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_CIRCLECI_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "config",
    [
        {"repository": "acme/infra"},
        {"repository": "gl/acme/infra"},
        {"repository": "gh/acme/infra/x"},
        {"repository": "gh/acme/.."},
        {"repository": "circleci/org/proj"},
        {"repository": "gh/acme/infra", "definition": "not-a-uuid"},
    ],
)
def test_config_is_checked(config: dict[str, str]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"circleci": CircleCi("t", URL, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_config() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/circleci/config.yml").read_text())
    assert list(doc["parameters"]) == ["weirkey_run", "weirkey_run_key", "workspace"]
    job = doc["jobs"]["weirkey"]
    env = job["environment"]
    assert env["WEIRKEY_API_URL"].startswith("https://")
    assert env["WEIRKEY_RUN_ID"] == "<< pipeline.parameters.weirkey_run >>"
    assert env["WEIRKEY_RUN_KEY"] == "<< pipeline.parameters.weirkey_run_key >>"
    (run,) = [s["run"] for s in job["steps"] if isinstance(s, dict) and "run" in s]
    script = run["command"]
    lines = [line.strip() for line in script.splitlines()]
    assert any(line.endswith(HASHED_INSTALL) for line in lines), "install hashed pins"
    assert any("-m venv --clear " in line for line in lines), "fresh venv"
    assert "weirkey==" not in script and "WEIRKEY_SDK" not in env
    assert "<<" not in script, "parameters go through the environment, never into a command"
    assert script.rstrip().endswith("weirkey terraform run")
    workflow = doc["workflows"]["weirkey"]
    assert workflow["jobs"] == [{"weirkey": {"context": "weirkey"}}]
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
