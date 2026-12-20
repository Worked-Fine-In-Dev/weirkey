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
from tests.test_cloud_build import NOT_CLOUD_BUILD
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.buildkite import Buildkite
from weirkey_server.terraform.pipeline import Runs

URL = "https://api.buildkite.com"
CONFIG = {"runner": "buildkite", "repository": "acme/infra", "workspace": "live/pay"}
BUILDS = "/v2/organizations/acme/pipelines/infra/builds"
RESULT_URL = "https://buildkite.com/acme/infra/builds/61"
STEP_URL = RESULT_URL + "#job"
# Set by other CI systems, where these tests may run; the step must read Buildkite's variables.
NOT_BUILDKITE = {**NOT_CLOUD_BUILD, **dict.fromkeys(["BRANCH_NAME", "WEIRKEY_PIPELINE_URL"])}


class FakeBuildkite:
    """Buildkite running the pipeline, whose step runs `weirkey terraform run` via the CLI."""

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
            **NOT_BUILDKITE,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GIT_COMMIT": "abc123",
            "BUILDKITE_BUILD_URL": STEP_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, variables: dict[str, str]) -> int:
        env = {**self.env, **variables, "BUILDKITE_BRANCH": self.branch}
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer bk-token"
        if req.url.path == f"{BUILDS}/61/cancel":
            assert req.method == "PUT"
            self.calls.append("cancel")
            return httpx.Response(200, json={"number": 61, "state": "canceling"})
        assert req.method == "POST" and req.url.path == BUILDS
        body = json.loads(req.content)
        assert body["branch"] == "main" and body["commit"] == "HEAD"
        variables = body["env"]
        assert set(variables) == {"WEIRKEY_RUN_ID", "WEIRKEY_RUN_KEY", "WEIRKEY_WORKSPACE"}
        assert variables["WEIRKEY_WORKSPACE"] == "live/pay"
        self.calls.append("create")
        if self.status != 201:
            return httpx.Response(self.status, json={"message": "Branch is not allowed"})
        if not self.idle:
            self.step(variables)
        return httpx.Response(
            201, json={"id": "f62a1b4d", "number": 61, "state": "scheduled", "web_url": RESULT_URL}
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeBuildkite:  # type: ignore[no-untyped-def]
    f = FakeBuildkite(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    bk = Buildkite("bk-token", URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"buildkite": bk})}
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
    assert fake.calls == ["create"]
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
    assert fake.calls == ["create", "cancel"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["create", "cancel"]


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (401, "Buildkite refused the token (401)"),
        (404, "Buildkite has no pipeline acme/infra"),
        (422, "Branch is not allowed"),
    ],
)
def test_create_errors_free_the_workspace(client, fake, ask, status, detail) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    fake.status = 201
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"buildkite": Buildkite(None, URL, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_BUILDKITE_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize("repository", ["acme", "acme/infra/x", "Acme/infra", "acme/../x"])
def test_repository_is_checked(repository: str) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, "repository": repository}, scope, utcnow())
    ex = TerraformExecutor({"buildkite": Buildkite("t", URL, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALL = (
    '"$$tmp/venv/bin/pip" install -q --require-hashes --only-binary :all: --no-deps'
    " \\ -r weirkey-requirements.txt"
)


def test_the_example_pipeline() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/buildkite/pipeline.yml").read_text())
    (step,) = doc["steps"]
    assert step["secrets"] == ["WEIRKEY_RUNNER_TOKEN"] and "env" not in step
    script = step["command"]
    # Pipeline upload interpolates single-$ variables; the job must read them itself.
    assert re.findall(r"(?<!\$)\$(?!\$)", script) == []
    # A fresh venv in the job's own temporary directory, with only the hashed wheels.
    assert 'python3 -m venv "$$tmp/venv"' in script and 'tmp="$$(mktemp -d)"' in script
    assert HASHED_INSTALL in " ".join(script.split()), "install hashed pins"
    assert "weirkey==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(
        r'WEIRKEY_API_URL=https://\S+ "\$\$tmp/venv/bin/weirkey" terraform run', last
    )
    assert """trap 'rm -rf "$$tmp"' EXIT""" in script
    assert 'export PLANFILE="$$tmp/weirkey.tfplan"' in script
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
