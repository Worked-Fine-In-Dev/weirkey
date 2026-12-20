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
from weirkey_server.terraform.jenkins import Jenkins
from weirkey_server.terraform.pipeline import Runs

URL = "https://ci.example.com/jenkins"
CONFIG = {"runner": "jenkins", "job": "infra/weirkey", "workspace": "live/pay"}
JOB = "/jenkins/job/infra/job/weirkey"
BUILD_URL = URL + "/job/infra/job/weirkey/42/"
TOKEN = "jenkins-api-token"
# Set by other CI systems, where these tests may run; the step must read Jenkins' variables.
NOT_JENKINS = dict.fromkeys(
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
        "WEIRKEY_PIPELINE_URL",
        "BASE_REPO_OWNER",
    ]
)


class FakeJenkins:
    """Jenkins building a job whose Jenkinsfile runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "main"
        self.idle = False
        self.status = 201
        self.run_id = ""
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_JENKINS,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GIT_COMMIT": "abc123",
            "WEIRKEY_WORKSPACE": "live/pay",
            "BUILD_URL": BUILD_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, run_id: str, run_key: str = "") -> int:
        env = {**self.env, "WEIRKEY_RUN_ID": run_id, "WEIRKEY_RUN_KEY": run_key}
        env["BRANCH_NAME"] = self.branch
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        basic = base64.b64encode(f"weirkey:{TOKEN}".encode()).decode()
        assert req.headers["authorization"] == f"Basic {basic}"
        path = req.url.path
        if path == "/jenkins/queue/cancelItem":
            assert req.method == "POST"
            self.calls.append(f"cancel queue {req.url.params['id']}")
            return httpx.Response(204)
        if path == f"{JOB}/api/json":
            assert req.method == "GET" and "builds[" in req.url.params["tree"]
            mine = {"parameters": [{"name": "weirkey_run", "value": self.run_id}]}
            other = {"parameters": [{"name": "weirkey_run", "value": "someone-else"}]}
            builds = [
                {"number": 43, "building": True, "actions": [{}, other]},
                {"number": 42, "building": True, "actions": [{}, mine]},
                {"number": 41, "building": False, "actions": [mine]},
            ]
            return httpx.Response(200, json={"builds": builds})
        if path.endswith("/stop"):
            assert req.method == "POST"
            self.calls.append(f"stop {path.split('/')[-2]}")
            return httpx.Response(302)
        assert req.method == "POST" and path == f"{JOB}/buildWithParameters"
        form = dict(httpx.QueryParams(req.content.decode()))
        assert set(form) == {"weirkey_run", "weirkey_run_key", "weirkey_workspace"}
        assert form["weirkey_workspace"] == "live/pay"
        self.run_id = form["weirkey_run"]
        self.calls.append("build")
        if self.status != 201:
            return httpx.Response(self.status, text="<html>error</html>")
        if not self.idle:
            self.step(self.run_id, form["weirkey_run_key"])
        return httpx.Response(201, headers={"Location": URL + "/queue/item/7/"})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeJenkins:  # type: ignore[no-untyped-def]
    f = FakeJenkins(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    jenkins = Jenkins(URL + "/", "weirkey", TOKEN, runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"jenkins": jenkins})}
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
    assert fake.calls == ["build"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True
    assert result["repository"] == "infra/weirkey" and "url" not in result
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == BUILD_URL and planned["payload"]["commit"] == "abc123"


def test_the_checkout_path_is_not_a_terraform_workspace(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["WORKSPACE"] = "/var/jenkins_home/workspace/infra/weirkey"
    assert ask.execute(ask()).json()["status"] == "completed"
    logged = [json.loads(line) for line in fake.log.read_text().splitlines()]
    assert [args[-1] for args in logged] == ["ws="] * 3


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and fake.calls == ["build"]


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_instance.web", "change": {"actions": ["delete", "create"]}}]
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "apply" not in fake.terraform_calls()


def test_a_pipeline_that_never_plans_is_cancelled(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["build", "cancel queue 7", "stop 42"]


@pytest.mark.parametrize("branch", ["feature", "feature/main", "main2"])
def test_another_branch_cannot_take_over_the_run(client, fake, ask, branch) -> None:  # type: ignore[no-untyped-def]
    fake.branch = branch
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["build", "cancel queue 7", "stop 42"]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (403, "Jenkins refused the token (403)"),
        (404, "Jenkins has no job infra/weirkey"),
        (500, "needs the weirkey_run, weirkey_run_key and weirkey_workspace parameters"),
    ],
)
def test_pipeline_errors_free_the_project(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 201
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_its_settings() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"jenkins": Jenkins(URL, "weirkey", None, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_JENKINS_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize("job", ["", "a//b", "a/../b", "/a", "a/b?c", "a/b#c", "..", 5])
def test_job_is_checked(job: Any) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, "job": job}, scope, utcnow())
    with pytest.raises(InvalidInputError):
        TerraformExecutor({"jenkins": Jenkins(URL, "u", TOKEN, None)}).plan(g)


def test_job_names_with_spaces_are_quoted() -> None:
    plan = {"repository": "Platform Team/weirkey"}
    assert Jenkins(URL, "u", TOKEN, None)._job(plan) == URL + "/job/Platform%20Team/job/weirkey"


HASHED_INSTALL = (
    '/bin/pip" install -q --require-hashes --only-binary :all: --no-deps'
    " -r weirkey-requirements.txt"
)


def test_the_example_jenkinsfile() -> None:
    text = (Path(__file__).parents[2] / "examples/jenkins/Jenkinsfile").read_text()
    assert "name: 'weirkey_run'" in text and "name: 'weirkey_workspace'" in text
    assert "password(name: 'weirkey_run_key'" in text
    assert (
        "file(credentialsId: 'weirkey-runner-token', variable: 'WEIRKEY_RUNNER_TOKEN_FILE')" in text
    )
    script = text[text.index("sh '''") + 6 : text.rindex("'''")]
    lines = [line.strip() for line in script.splitlines()]
    assert any(line.endswith(HASHED_INSTALL) for line in lines), "install hashed pins"
    assert any("-m venv --clear " in line for line in lines), "fresh venv"
    assert "weirkey==" not in text
    assert "${" not in script, "parameters go through env, never into sh"
    assert script.rstrip().endswith('"$venv/bin/weirkey" terraform run')
    assert '"WEIRKEY_RUN_KEY=${params.weirkey_run_key}"' in text and "RUN_KEY" not in script
    assert 'PLANFILE="$(mktemp -d)/' in script, "keep the plan out of the job's workspace"
    # The script's own checks match what Weirkey sends (Groovy halves the backslashes).
    ws = re.search(r"grep -Eqx '(\\\\\.\|[^']+)'", script)
    assert ws is not None
    pattern = re.compile(ws.group(1).replace("\\\\", "\\"))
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
