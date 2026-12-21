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
from weirkey_server.errors import ExecutorError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.gitlab_ci import GitLabCi
from weirkey_server.terraform.pipeline import Runs, new_key

URL = "https://gitlab.example.com"
CONFIG = {"runner": "gitlab-ci", "repository": "acme/platform/infra", "workspace": "live/pay"}
PIPELINE_URL = "https://gitlab.example.com/acme/platform/infra/-/pipelines/61"
JOB_URL = "https://gitlab.example.com/acme/platform/infra/-/jobs/7"
PROJECT = "/api/v4/projects/acme%2Fplatform%2Finfra"
# Set in GitHub Actions, where these tests may run; the step must read GitLab's variables.
NOT_GITLAB = dict.fromkeys(
    ["GITHUB_REF_NAME", "GITHUB_SHA", "HEAD_BRANCH_NAME", "HEAD_COMMIT", "WEIRKEY_PIPELINE_URL"]
)


class FakeGitLab:
    """GitLab starting a pipeline whose weirkey job runs `weirkey terraform run` via the CLI."""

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
            **NOT_GITLAB,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "CI_COMMIT_SHA": "abc123",
            "WEIRKEY_WORKSPACE": "live/pay",
            "CI_JOB_URL": JOB_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, run_id: str, run_key: str = "") -> int:
        env = {**self.env, "WEIRKEY_RUN_ID": run_id, "WEIRKEY_RUN_KEY": run_key}
        env["CI_COMMIT_REF_NAME"] = self.branch
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["private-token"] == "gl-token"
        if req.url.raw_path.decode() == f"{PROJECT}/pipelines/61/cancel":
            self.calls.append("cancel")
            return httpx.Response(200, json={"id": 61, "status": "canceled"})
        assert req.url.raw_path.decode() == f"{PROJECT}/pipeline"
        body = json.loads(req.content)
        assert body["ref"] == "main" and body["inputs"]["workspace"] == "live/pay"
        self.calls.append("create")
        if self.status != 201:
            return httpx.Response(self.status, json={"message": {"base": ["Insufficient"]}})
        if not self.idle:
            self.step(body["inputs"]["weirkey_run"], body["inputs"]["weirkey_run_key"])
        return httpx.Response(201, json={"id": 61, "status": "pending", "web_url": PIPELINE_URL})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeGitLab:  # type: ignore[no-untyped-def]
    f = FakeGitLab(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    gitlab = GitLabCi("gl-token", URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"gitlab-ci": gitlab})}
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
    assert fake.calls == ["create"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == PIPELINE_URL
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == JOB_URL and planned["payload"]["commit"] == "abc123"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and "cancel" not in fake.calls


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
    assert fake.calls == ["create", "cancel"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["create", "cancel"]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, "GitLab refused the token (401)"),
        (404, "GitLab has no project acme/platform/infra"),
        (400, "needs the weirkey_run, weirkey_run_key and workspace inputs"),
    ],
)
def test_pipeline_errors_free_the_project(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 201
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"gitlab-ci": GitLabCi(None, URL, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_GITLAB_TOKEN"):
        ex.run(g, ex.plan(g))


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_pipeline() -> None:
    root = Path(__file__).parents[2]
    header, ci = yaml.safe_load_all((root / "examples/gitlab-ci/weirkey.gitlab-ci.yml").read_text())
    inputs = header["spec"]["inputs"]
    assert set(inputs) == {"weirkey_run", "weirkey_run_key", "workspace"}
    assert ci["variables"]["WEIRKEY_RUN_KEY"] == "$[[ inputs.weirkey_run_key ]]"
    key = re.compile(inputs["weirkey_run_key"]["regex"])
    assert key.match("") and key.match(new_key()) and not key.match("a b")
    for i in inputs.values():
        assert "(?" not in i["regex"], "GitLab uses RE2, which has no lookaround"
    run = re.compile(inputs["weirkey_run"]["regex"])
    assert run.match("") and run.match("0b6f2a8e-5a1e-4c3b-9b1f-2f7d8f1e9c3a")
    ws = re.compile(inputs["workspace"]["regex"])
    for name in ["live/pay", "teams/aws_net.v2", "."]:
        assert ws.match(name) and WORKSPACE.match(name)
    assert not ws.match("x\ny") and not ws.match("/etc")
    job = ci["weirkey"]
    assert any(line.endswith(HASHED_INSTALL) for line in job["script"]), "install hashed pins"
    assert any("-m venv --clear " in line for line in job["script"]), "fresh venv"
    assert not any("weirkey==" in line for line in job["script"])
    assert job["rules"] == [{"if": '$CI_PIPELINE_SOURCE == "api" && $WEIRKEY_RUN_ID'}]
    assert job["interruptible"] is False and job["resource_group"].startswith("weirkey-")
    assert job["script"][-1].endswith("weirkey terraform run")
    assert all("$[[" not in line for line in job["script"]), "inputs go through variables"


def test_a_replayed_dispatch_key_fails_the_run(client, fake, ask, app, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # The key the build was started with only claims the run once: replayed, it fails the run.
    replayed = replay_the_dispatched_key(monkeypatch, app)
    r = ask.execute(ask())
    assert replayed == [404, 404]
    assert r.status_code == 502 and "second step" in r.json()["detail"]
    assert "apply" not in fake.terraform_calls()
