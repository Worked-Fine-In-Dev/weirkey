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
from weirkey_server.terraform.azure_devops import AzureDevOps
from weirkey_server.terraform.pipeline import Runs

URL = "https://dev.azure.com"
CONFIG = {
    "runner": "azure-devops",
    "organization": "acme",
    "project": "Platform Infra",
    "pipeline": 12,
    "workspace": "live/pay",
}
RUN_URL = "https://dev.azure.com/acme/Platform%20Infra/_build/results?buildId=61"
API = "/acme/Platform%20Infra/_apis"
PAT = "ado-pat"
# Set by other CI systems, where these tests may run; the step must read Azure DevOps' variables.
NOT_AZURE = dict.fromkeys(
    [
        "GITHUB_REF_NAME",
        "GITHUB_SHA",
        "CI_COMMIT_REF_NAME",
        "CI_COMMIT_SHA",
        "CI_JOB_URL",
        "HEAD_BRANCH_NAME",
        "HEAD_COMMIT",
    ]
)


class FakeAzureDevOps:
    """Azure DevOps running a pipeline whose job runs `weirkey terraform run` via the CLI."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "refs/heads/main"
        self.idle = False
        self.status = 200
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_AZURE,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "BUILD_SOURCEVERSION": "abc123",
            "WEIRKEY_WORKSPACE": "live/pay",
            "WEIRKEY_PIPELINE_URL": RUN_URL,
        }
        monkeypatch.setattr(
            terraform_step, "make_http", lambda: _Step(app, headers=auth(RUNNER_TOKEN))
        )
        self.outputs: list[str] = []

    def step(self, run_id: str, run_key: str = "") -> int:
        env = {**self.env, "WEIRKEY_RUN_ID": run_id, "WEIRKEY_RUN_KEY": run_key}
        env["BUILD_SOURCEBRANCH"] = self.branch
        result = CliRunner().invoke(terraform_step.app, ["run"], env=env)
        self.outputs.append(result.output)
        return result.exit_code

    def terraform_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return [json.loads(line)[0] for line in self.log.read_text().splitlines()]

    def handle(self, req: httpx.Request) -> httpx.Response:
        basic = base64.b64encode(f":{PAT}".encode()).decode()
        assert req.headers["authorization"] == f"Basic {basic}"
        assert req.url.params["api-version"] == "7.1"
        path = req.url.raw_path.decode().split("?")[0]
        if path == f"{API}/build/builds/61":
            assert req.method == "PATCH" and json.loads(req.content) == {"status": "cancelling"}
            self.calls.append("cancel")
            return httpx.Response(200, json={"id": 61, "status": "cancelling"})
        assert req.method == "POST" and path == f"{API}/pipelines/12/runs"
        body = json.loads(req.content)
        assert body["resources"]["repositories"]["self"]["refName"] == "refs/heads/main"
        params = body["templateParameters"]
        assert params["workspace"] == "live/pay"
        # The claim code goes as a secret variable, never as a parameter the run's page shows.
        assert set(params) == {"weirkey_run", "workspace"}
        key = body["variables"]["weirkey_run_key"]
        assert set(body["variables"]) == {"weirkey_run_key"} and key["isSecret"] is True
        self.calls.append("run")
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Unexpected parameter"})
        if not self.idle:
            self.step(params["weirkey_run"], key["value"])
        links = {"web": {"href": RUN_URL}}
        return httpx.Response(200, json={"id": 61, "state": "inProgress", "_links": links})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeAzureDevOps:  # type: ignore[no-untyped-def]
    f = FakeAzureDevOps(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    ado = AzureDevOps(PAT, URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"azure-devops": ado})}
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
    assert result["applied"] is True and result["url"] == RUN_URL
    assert result["repository"] == "acme/Platform Infra"
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["url"] == RUN_URL and planned["payload"]["commit"] == "abc123"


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
    assert fake.calls == ["run", "cancel"]


@pytest.mark.parametrize("branch", ["refs/heads/feature", "refs/heads/feature/main", "main2"])
def test_another_branch_cannot_take_over_the_run(client, fake, ask, branch) -> None:  # type: ignore[no-untyped-def]
    fake.branch = branch
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["run", "cancel"]


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (203, "Azure DevOps refused the token (203)"),
        (401, "Azure DevOps refused the token (401)"),
        (404, "Azure DevOps has no pipeline 12 in acme/Platform Infra"),
        (400, "needs the weirkey_run and workspace parameters and the weirkey_run_key variable"),
    ],
)
def test_pipeline_errors_free_the_project(client, fake, ask, status, error) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and error in r.json()["detail"]
    fake.status = 200
    assert ask.execute(ask()).json()["status"] == "completed"


def test_needs_a_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"azure-devops": AzureDevOps(None, URL, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_AZURE_DEVOPS_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "change",
    [
        {"organization": "acme/x"},
        {"project": "a/b"},
        {"project": "_hidden"},
        {"project": "x" * 65},
        {"pipeline": "12"},
        {"pipeline": True},
        {"pipeline": 0},
    ],
)
def test_config_is_checked(change: dict[str, Any]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **change}, scope, utcnow())
    with pytest.raises(InvalidInputError):
        TerraformExecutor({"azure-devops": AzureDevOps(PAT, URL, None)}).plan(g)


def test_a_full_ref_is_bound_by_its_branch_name() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, "ref": "refs/heads/release"}, scope, utcnow())
    assert AzureDevOps(PAT, URL, None).describe(g)["ref"] == "release"


def test_an_entra_token_is_a_bearer_token() -> None:
    jwt = "eyJ0eXAi.eyJhdWQi.c2ln"
    assert AzureDevOps(jwt, URL, None)._headers() == {"Authorization": f"Bearer {jwt}"}


HASHED_INSTALL = (
    "/bin/pip install -q --require-hashes --only-binary :all: --no-deps -r weirkey-requirements.txt"
)


def test_the_example_pipeline() -> None:
    root = Path(__file__).parents[2]
    doc = yaml.safe_load((root / "examples/azure-devops/weirkey.azure-pipelines.yml").read_text())
    assert doc["trigger"] == "none" and doc["pr"] == "none"
    assert [p["name"] for p in doc["parameters"]] == ["weirkey_run", "workspace"]
    # Set at queue time as a secret: a variable in the YAML couldn't be overridden.
    assert all("weirkey_run_key" not in str(v) for v in doc["variables"])
    assert {"group": "weirkey"} in doc["variables"]
    (step,) = [s for s in doc["jobs"][0]["steps"] if "script" in s]
    lines = [line.strip() for line in step["script"].splitlines()]
    assert any(line.endswith(HASHED_INSTALL) for line in lines), "install hashed pins"
    assert any("-m venv --clear " in line for line in lines), "fresh venv"
    assert "weirkey==" not in step["script"]
    assert "${{" not in step["script"] and "$(" not in step["script"].replace(
        "$(lsb_release -cs)", ""
    ), "parameters go through env, never into the script"
    assert step["script"].rstrip().endswith("weirkey terraform run")
    assert step["env"]["WEIRKEY_RUN_ID"] == "${{ parameters.weirkey_run }}"
    assert step["env"]["WEIRKEY_RUN_KEY"] == "$(weirkey_run_key)"
    # The script's own checks match what Weirkey sends.
    ws = re.search(r"grep -Eqx '(\\\.\|[^']+)'", step["script"])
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
