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
from weirkey_server.terraform.harness import Harness
from weirkey_server.terraform.pipeline import Runs

URL = "https://app.harness.io"
CONFIG = {
    "runner": "harness",
    "account": "acct_1",
    "org": "default",
    "project": "infra",
    "pipeline": "weirkey",
    "workspace": "live/pay",
}
EXECUTE = "/pipeline/api/pipeline/execute"
RESULT_URL = (
    "https://app.harness.io/ng/#/account/acct_1/ci/orgs/default/projects/infra"
    "/pipelines/weirkey/executions/exec-61/pipeline"
)
STEP_URL = "https://app.harness.io/ng/account/acct_1/executions/exec-61"
# Set by other CI systems, where these tests may run; the step must read Harness's variables.
NOT_HARNESS = {
    **NOT_CLOUD_BUILD,
    **dict.fromkeys(["BUILDKITE_BRANCH", "BUILDKITE_BUILD_URL", "BUILD_URL", "CI_JOB_URL"]),
}


class FakeHarness:
    """Harness executing the pipeline, whose step runs `weirkey terraform run` via the CLI."""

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
            **NOT_HARNESS,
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

    def step(self, variables: dict[str, str]) -> int:
        env = {**self.env, **variables, "BRANCH_NAME": self.branch}
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == "pat.acct_1.token"
        q = req.url.params
        assert (q["accountIdentifier"], q["orgIdentifier"], q["projectIdentifier"]) == (
            "acct_1",
            "default",
            "infra",
        )
        if req.url.path == f"{EXECUTE}/interrupt/exec-61":
            assert req.method == "PUT" and q["interruptType"] == "AbortAll"
            self.calls.append("abort")
            return httpx.Response(200, json={"status": "SUCCESS", "data": {}})
        assert req.method == "POST" and req.url.path == f"{EXECUTE}/weirkey"
        assert req.headers["content-type"] == "application/yaml" and q["moduleType"] == "CI"
        doc = yaml.safe_load(req.content)["pipeline"]
        assert doc["identifier"] == "weirkey"
        build = doc["properties"]["ci"]["codebase"]["build"]
        assert build == {"type": "branch", "spec": {"branch": "main"}}
        variables = {v["name"]: v["value"] for v in doc["variables"]}
        assert set(variables) == {"weirkey_run_id", "weirkey_run_key", "weirkey_workspace"}
        assert variables["weirkey_workspace"] == "live/pay"
        self.calls.append("execute")
        if self.status != 200:
            return httpx.Response(self.status, json={"status": "ERROR", "message": "Bad input"})
        if not self.idle:
            self.step(
                {
                    "WEIRKEY_RUN_ID": variables["weirkey_run_id"],
                    "WEIRKEY_RUN_KEY": variables["weirkey_run_key"],
                    "WEIRKEY_WORKSPACE": variables["weirkey_workspace"],
                }
            )
        return httpx.Response(
            200,
            json={
                "status": "SUCCESS",
                "data": {"planExecution": {"uuid": "exec-61", "status": "RUNNING"}},
            },
        )


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeHarness:  # type: ignore[no-untyped-def]
    f = FakeHarness(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    h = Harness("pat.acct_1.token", URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"harness": h})}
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
    assert fake.calls == ["execute"]
    assert fake.terraform_calls() == ["plan", "show", "apply"]
    result = r.json()["execution"]["result"]
    assert result["applied"] is True and result["url"] == RESULT_URL
    assert result["repository"] == "acct_1/default/infra/weirkey"
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == STEP_URL and planned["payload"]["commit"] == "abc123"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and "abort" not in fake.calls


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_instance.web", "change": {"actions": ["delete", "create"]}}]
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "apply" not in fake.terraform_calls()


def test_an_execution_that_never_plans_is_aborted(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.idle = True
    r = ask.execute(ask())
    assert r.status_code == 502 and "window ended" in r.json()["detail"]
    assert fake.calls == ["execute", "abort"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["execute", "abort"]


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (401, "Harness refused the token (401)"),
        (404, "Harness has no pipeline default/infra/weirkey"),
        (400, "Bad input"),
    ],
)
def test_execute_errors_free_the_workspace(client, fake, ask, status, detail) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    fake.status = 200
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"harness": Harness(None, URL, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_HARNESS_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "change",
    [
        {"account": None},
        {"account": "a/b"},
        {"org": "my-org"},
        {"project": "1infra"},
        {"pipeline": "../x"},
        {"ref": "main..x"},
    ],
)
def test_config_is_checked(change: dict[str, Any]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **change}, scope, utcnow())
    ex = TerraformExecutor({"harness": Harness("t", URL, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALLS = [
    '"$tmp/uv/bin/pip" install -q --require-hashes --only-binary :all: --no-deps'
    " \\ -r weirkey-uv-requirements.txt",
    '"$tmp/uv/bin/uv" pip install -q --python "$tmp/venv/bin/python" --require-hashes'
    " \\ --only-binary :all: --no-deps -r weirkey-requirements.txt",
]


def test_the_example_pipeline() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/harness/pipeline.yaml").read_text())["pipeline"]
    assert doc["properties"]["ci"]["codebase"]["build"] == "<+input>"
    assert {v["name"]: v["value"] for v in doc["variables"]} == {
        "weirkey_run_id": "<+input>",
        "weirkey_run_key": "<+input>",
        "weirkey_workspace": "<+input>",
    }
    ((stage,),) = [[s["stage"] for s in doc["stages"]]]
    (step,) = [s["step"] for s in stage["spec"]["execution"]["steps"]]
    assert '/uv" venv -q --python 3.12' in step["spec"]["command"]
    assert "export UV_NO_CONFIG=1 " in step["spec"]["command"]
    assert step["timeout"] == "1d"
    env = step["spec"]["envVariables"]
    assert env["BRANCH_NAME"] == "<+codebase.branch>"
    assert env["WEIRKEY_RUN_ID"] == "<+pipeline.variables.weirkey_run_id>"
    assert env["WEIRKEY_RUN_KEY"] == "<+pipeline.variables.weirkey_run_key>"
    assert env["WEIRKEY_RUNNER_TOKEN"].startswith("<+secrets.getValue(")
    script = step["spec"]["command"]
    # Harness resolves expressions in the script's text; inputs must arrive as variables.
    assert "<+" not in script
    # Fresh venvs in the step's own temporary directory, with only the hashed wheels.
    assert 'python3 -m venv "$tmp/uv"' in script and 'tmp="$(mktemp -d)"' in script
    flat = " ".join(script.split())
    for install in HASHED_INSTALLS:
        assert install in flat, "install hashed pins"
    assert "weirkey==" not in script and "uv==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(r'WEIRKEY_API_URL=https://\S+ "\$tmp/venv/bin/weirkey" terraform run', last)
    assert """trap 'rm -rf "$tmp"' EXIT""" in script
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
