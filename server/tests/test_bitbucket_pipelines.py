import base64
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
from weirkey_server.terraform.bitbucket_pipelines import BitbucketPipelines
from weirkey_server.terraform.pipeline import Runs

API = "https://api.bitbucket.example/2.0"
CONFIG = {"runner": "bitbucket-pipelines", "repository": "acme/infra", "workspace": "live/pay"}
REPO = "/2.0/repositories/acme/infra/pipelines"
UUID = "{0b6f2a8e-5a1e-4c3b-9b1f-2f7d8f1e9c3a}"
RESULT_URL = "https://bitbucket.org/acme/infra/pipelines/results/61"
STEP_URL = RESULT_URL + "/steps/x"
# Set by other CI systems, where these tests may run; the step must read Bitbucket's variables.
NOT_BITBUCKET = dict.fromkeys(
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
        "BASE_REPO_OWNER",
    ]
)


class FakeBitbucket:
    """Bitbucket running a custom pipeline whose step runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "main"
        self.idle = False
        self.status = 201
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_BITBUCKET,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "BITBUCKET_COMMIT": "abc123",
            "WEIRKEY_PIPELINE_URL": STEP_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, variables: dict[str, str]) -> int:
        env = {**self.env, **variables, "BITBUCKET_BRANCH": self.branch}
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer bb-token"
        path = req.url.raw_path.decode()
        if path == f"{REPO}/%7B0b6f2a8e-5a1e-4c3b-9b1f-2f7d8f1e9c3a%7D/stopPipeline":
            self.calls.append("stop")
            return httpx.Response(204)
        assert path == f"{REPO}/" and req.method == "POST"
        body = json.loads(req.content)
        assert body["target"] == {
            "type": "pipeline_ref_target",
            "ref_type": "branch",
            "ref_name": "main",
            "selector": {"type": "custom", "pattern": "weirkey"},
        }
        variables = {v["key"]: v["value"] for v in body["variables"]}
        assert variables["WEIRKEY_WORKSPACE"] == "live/pay"
        self.calls.append("run")
        if self.status != 201:
            error = {"type": "error", "error": {"message": "Not found: custom weirkey"}}
            return httpx.Response(self.status, json=error)
        if not self.idle:
            self.step(variables)
        return httpx.Response(201, json={"uuid": UUID, "build_number": 61})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeBitbucket:  # type: ignore[no-untyped-def]
    f = FakeBitbucket(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    bitbucket = BitbucketPipelines("bb-token", None, API + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"bitbucket-pipelines": bitbucket})}
    return f


@pytest.fixture
def ask(client: TestClient, make_actor):  # type: ignore[no-untyped-def]
    client.post(
        "/v1/systems",
        json={"name": "infra", "kind": "terraform", "environment": "staging", "config": CONFIG},
    )
    system = next(s for s in client.get("/v1/systems").json() if s["name"] == "infra")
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

    def _execute(rid: str) -> httpx.Response:
        return client.post(f"/v1/requests/{rid}/execute", headers=auth(dev["token"]))

    _ask.execute = _execute  # type: ignore[attr-defined]
    return _ask


def test_apply_runs_only_the_checked_targeted_plan(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    rid = ask()
    r = ask.execute(rid)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "completed"
    assert fake.calls == ["run"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == RESULT_URL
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


def test_a_pipeline_that_never_plans_is_stopped(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["run", "stop"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["run", "stop"]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "Bitbucket refused the token (401)"),
        (404, "Bitbucket has no repository acme/infra"),
        (400, "Not found: custom weirkey; bitbucket-pipelines.yml needs the custom pipeline"),
    ],
)
def test_pipeline_errors_free_the_workspace(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 201
    assert ask.execute(ask()).json()["status"] == "completed"


def test_one_run_per_repository(app, fake, ask) -> None:  # type: ignore[no-untyped-def]
    # A run in another directory of the repository holds it.
    bitbucket = app.state.executors["terraform"]._runners["bitbucket-pipelines"]
    scope = {"action": "terraform.apply", "resources": ["aws_instance.web"]}
    other = Grant(
        ask(), "infra", {**CONFIG, "workspace": "live/b"}, scope, utcnow() + timedelta(hours=1)
    )
    plan = app.state.executors["terraform"].plan(other)
    bitbucket._runs.open(
        other, plan, "bitbucket-pipelines", "bitbucket-pipelines:acme/infra", "main"
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "another Weirkey request is running" in r.json()["detail"]
    assert fake.calls == []


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"bitbucket-pipelines": BitbucketPipelines(None, None, API, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_BITBUCKET_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize("repository", ["acme", "acme/infra/x", "acme/..", "acme/a b", "../x"])
def test_repository_is_workspace_and_slug(repository: str) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, "repository": repository}, scope, utcnow())
    ex = TerraformExecutor({"bitbucket-pipelines": BitbucketPipelines("t", None, API, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


def test_an_api_token_uses_its_email() -> None:
    headers = BitbucketPipelines("tok", "ops@acme.example", API, None)._headers()
    assert headers == {
        "Authorization": "Basic " + base64.b64encode(b"ops@acme.example:tok").decode()
    }


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_pipeline() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load(
        (root / "examples/bitbucket-pipelines/bitbucket-pipelines.yml").read_text()
    )
    variables, step = doc["pipelines"]["custom"]["weirkey"]
    names = [v["name"] for v in variables["variables"]]
    assert names == ["WEIRKEY_RUN_ID", "WEIRKEY_RUN_KEY", "WEIRKEY_WORKSPACE"]
    step = step["step"]
    assert step["deployment"] == "weirkey"
    script = step["script"]
    assert any(line.endswith(HASHED_INSTALL) for line in script), "install hashed pins"
    assert any("-m venv --clear " in line for line in script), "fresh venv"
    assert not any("weirkey==" in line for line in script)
    assert any(line.startswith("export WEIRKEY_API_URL=https://") for line in script)
    assert script[-1].endswith("weirkey terraform run")
    # The script's own checks match what Weirkey sends.
    ws = re.search(r"grep -Eqx '(\\\.\|[^']+)'", "\n".join(script))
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
