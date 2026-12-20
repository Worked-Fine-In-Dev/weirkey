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
from google.auth.exceptions import DefaultCredentialsError, RefreshError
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
from tests.test_codebuild import NOT_CODEBUILD
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, cloud_build, pipeline
from weirkey_server.terraform.cloud_build import CloudBuild
from weirkey_server.terraform.pipeline import Runs

TRIGGER = "0e5f6a1b-2c3d-4e5f-8a9b-0c1d2e3f4a5b"
CONFIG = {
    "runner": "google-cloud-build",
    "project": "acme-infra",
    "location": "us-central1",
    "trigger": TRIGGER,
    "workspace": "live/pay",
}
BUILD = "7d3b1c2a-9e8f-4a6b-b5c4-d3e2f1a0b9c8"
PREFIX = "/v1/projects/acme-infra/locations/us-central1"
RESULT_URL = f"https://console.cloud.google.com/cloud-build/builds;region=us-central1/{BUILD}"
STEP_URL = RESULT_URL + "?project=acme-infra"
# Set by other CI systems, where these tests may run; the step must read Cloud Build's variables.
NOT_CLOUD_BUILD = {
    **NOT_CODEBUILD,
    **dict.fromkeys(["CODEBUILD_SOURCE_VERSION", "CODEBUILD_RESOLVED_SOURCE_VERSION"]),
    **dict.fromkeys(["CODEBUILD_BUILD_URL", "CIRCLE_BRANCH", "CIRCLE_SHA1"]),
}


class FakeCloudBuild:
    """Cloud Build running the trigger's config, which runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "main"
        self.idle = False
        self.status = 200
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_CLOUD_BUILD,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GIT_COMMIT": "abc123",
            "WEIRKEY_PIPELINE_URL": STEP_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, substitutions: dict[str, str]) -> int:
        env = {
            **self.env,
            "WEIRKEY_RUN_ID": substitutions["_WEIRKEY_RUN_ID"],
            "WEIRKEY_RUN_KEY": substitutions["_WEIRKEY_RUN_KEY"],
            "WEIRKEY_WORKSPACE": substitutions["_WEIRKEY_WORKSPACE"],
            "BRANCH_NAME": self.branch,
        }
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.method == "POST" and req.headers["authorization"] == "Bearer g-token"
        body = json.loads(req.content)
        if req.url.path == f"{PREFIX}/builds/{BUILD}:cancel":
            assert body == {
                "name": f"{PREFIX[4:]}/builds/{BUILD}",
                "projectId": "acme-infra",
                "id": BUILD,
            }
            self.calls.append("cancel")
            return httpx.Response(200, json={"id": BUILD, "status": "CANCELLED"})
        assert req.url.path == f"{PREFIX}/triggers/{TRIGGER}:run"
        assert body["projectId"] == "acme-infra" and body["triggerId"] == TRIGGER
        assert body["source"]["branchName"] == "main"
        substitutions = body["source"]["substitutions"]
        assert substitutions["_WEIRKEY_WORKSPACE"] == "live/pay"
        self.calls.append("run")
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "trigger not runnable"}})
        if not self.idle:
            self.step(substitutions)
        build = {"id": BUILD, "status": "QUEUED", "logUrl": RESULT_URL}
        return httpx.Response(200, json={"name": "operations/x", "metadata": {"build": build}})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeCloudBuild:  # type: ignore[no-untyped-def]
    f = FakeCloudBuild(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    cb = CloudBuild(runs, lambda: "g-token", lambda: True, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"google-cloud-build": cb})}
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
    assert fake.calls == ["run"]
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


def test_a_build_that_never_plans_is_cancelled(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["run", "cancel"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["run", "cancel"]


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (403, "Google refused Weirkey's credentials"),
        (404, f"no trigger acme-infra/us-central1/{TRIGGER}"),
        (400, "trigger not runnable"),
    ],
)
def test_trigger_errors_free_the_workspace(client, fake, ask, status, detail) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    fake.status = 200
    assert ask.execute(ask()).json()["status"] == "completed"


def test_a_failed_token_refresh_is_reported(app, ask, clock) -> None:  # type: ignore[no-untyped-def]
    def token() -> str:
        raise RefreshError("expired")

    runs = Runs(app.state.session_factory, sleep=clock)
    cb = CloudBuild(runs, token, lambda: True, httpx.MockTransport(lambda _: httpx.Response(500)))
    app.state.executors = {"terraform": TerraformExecutor({"google-cloud-build": cb})}
    r = ask.execute(ask())
    assert r.status_code == 502 and "Google credentials failed: RefreshError" in r.text


def test_default_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(**_: Any) -> Any:
        raise DefaultCredentialsError("none")

    monkeypatch.setattr(cloud_build.google.auth, "default", missing)
    assert cloud_build._DefaultCredentials().ready() is False

    class Creds:
        valid, token, refreshed = False, None, 0

        def refresh(self, _: Any) -> None:
            self.valid, self.token, self.refreshed = True, "fresh", self.refreshed + 1

    creds = Creds()
    monkeypatch.setattr(cloud_build.google.auth, "default", lambda **kw: (creds, "p"))
    adc = cloud_build._DefaultCredentials()
    assert adc.ready() and adc() == "fresh" and adc() == "fresh" and creds.refreshed == 1


def test_needs_google_credentials() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"google-cloud-build": CloudBuild(None, ready=lambda: False)})
    with pytest.raises(ExecutorError, match="Google credentials"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "config",
    [
        {"project": None},
        {"project": "Acme"},
        {"project": "acme/infra"},
        {"location": "us-central"},
        {"location": "../x"},
        {"trigger": None},
        {"trigger": "a/b"},
        {"ref": ""},
        {"ref": "main..x"},
        {"ref": "feat/[ab]*"},
    ],
)
def test_config_is_checked(config: dict[str, str]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"google-cloud-build": CloudBuild(None, ready=lambda: True)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_config() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/google-cloud-build/cloudbuild.yaml").read_text())
    assert doc["options"]["automapSubstitutions"] is True
    assert "substitutions" not in doc, "defaults would let a manual run look like Weirkey's"
    (step,) = doc["steps"]
    assert step["secretEnv"] == ["WEIRKEY_RUNNER_TOKEN"]
    script = step["script"]
    lines = [line.strip() for line in script.splitlines()]
    assert any(line.endswith(HASHED_INSTALL) for line in lines), "install hashed pins"
    assert any("-m venv --clear " in line for line in lines), "fresh venv"
    assert "weirkey==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(r"WEIRKEY_API_URL=https://\S+ /tmp/weirkey/bin/weirkey terraform run", last)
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
