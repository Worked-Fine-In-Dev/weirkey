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
from tests.test_cloud_build import NOT_CLOUD_BUILD
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.pipeline import Runs
from weirkey_server.terraform.teamcity import TeamCity

URL = "https://teamcity.acme.example"
CONFIG = {"runner": "teamcity", "build_configuration": "Infra_Weirkey", "workspace": "live/pay"}
RESULT_URL = URL + "/buildConfiguration/Infra_Weirkey/61"
STEP_URL = RESULT_URL
# Set by other CI systems, where these tests may run; the step must read TeamCity's variables.
NOT_TEAMCITY = {**NOT_CLOUD_BUILD, **dict.fromkeys(["BRANCH_NAME", "WEIRKEY_PIPELINE_URL"])}


class FakeTeamCity:
    """TeamCity running the pipeline, whose step runs `weirkey terraform run` via the CLI."""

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
            **NOT_TEAMCITY,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GIT_COMMIT": "abc123",
            "BUILD_URL": STEP_URL,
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
        assert req.headers["authorization"] == "Bearer tc-token"
        assert req.method == "POST"
        body = json.loads(req.content)
        if req.url.path in ("/app/rest/buildQueue/id:61", "/app/rest/builds/id:61"):
            assert body["readdIntoQueue"] is False
            self.calls.append(req.url.path.split("/")[3])
            # The build has started, so it's no longer in the queue.
            started = req.url.path.startswith("/app/rest/builds/")
            return httpx.Response(200 if started else 404, json={})
        assert req.url.path == "/app/rest/buildQueue"
        assert body["buildType"] == {"id": "Infra_Weirkey"} and body["branchName"] == "main"
        assert body["personal"] is False
        props = {p["name"]: p["value"] for p in body["properties"]["property"]}
        assert set(props) == {"env.WEIRKEY_RUN_ID", "env.WEIRKEY_RUN_KEY", "env.WEIRKEY_WORKSPACE"}
        # Only the claim code is secret, so TeamCity hides it from whoever can see the build.
        types = {p["name"]: p.get("type") for p in body["properties"]["property"]}
        assert types == {
            "env.WEIRKEY_RUN_ID": None,
            "env.WEIRKEY_RUN_KEY": {"rawValue": "password"},
            "env.WEIRKEY_WORKSPACE": None,
        }
        assert props["env.WEIRKEY_WORKSPACE"] == "live/pay"
        self.calls.append("queue")
        if self.status != 200:
            return httpx.Response(self.status, text="Branch is not allowed")
        if not self.idle:
            self.step({k.removeprefix("env."): v for k, v in props.items()})
        return httpx.Response(200, json={"id": 61, "state": "queued", "webUrl": RESULT_URL})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeTeamCity:  # type: ignore[no-untyped-def]
    f = FakeTeamCity(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    bk = TeamCity("tc-token", URL + "/", runs, httpx.MockTransport(f.handle))
    app.state.executors = {"terraform": TerraformExecutor({"teamcity": bk})}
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
    assert fake.calls == ["queue"]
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
    assert fake.calls == ["queue", "buildQueue", "builds"]


def test_another_branch_cannot_take_over_the_run(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.branch = "feature"
    r = ask.execute(ask())
    assert r.status_code == 502 and "no open Weirkey run" in fake.outputs[0]
    assert fake.terraform_calls() == [] and fake.calls == ["queue", "buildQueue", "builds"]


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (401, "TeamCity refused the token (401)"),
        (404, "TeamCity has no build configuration Infra_Weirkey"),
        (422, "Branch is not allowed"),
    ],
)
def test_create_errors_free_the_workspace(client, fake, ask, status, detail) -> None:  # type: ignore[no-untyped-def]
    fake.status = status
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    fake.status = 200
    assert ask.execute(ask()).json()["status"] == "completed"


@pytest.mark.parametrize(("token", "url"), [(None, URL), ("t", None)])
def test_needs_a_token_and_url(token: str | None, url: str | None) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"teamcity": TeamCity(token, url, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_TEAMCITY_URL, WEIRKEY_TEAMCITY_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "config",
    [
        {"build_configuration": "acme/infra"},
        {"build_configuration": "1Infra"},
        {"build_configuration": "Infra Weirkey"},
        {"build_configuration": None},
        {"ref": "a..b"},
        {"ref": "-x"},
    ],
)
def test_config_is_checked(config: dict[str, Any]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"teamcity": TeamCity("t", URL, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


HASHED_INSTALL = (
    '"$tmp/venv/bin/pip" install -q --require-hashes --only-binary :all: --no-deps'
    " \\ -r weirkey-requirements.txt"
)


def test_the_example_build() -> None:
    root = Path(__file__).parents[2] / "examples/teamcity"
    kts = (root / "settings.kts").read_text()
    assert 'scriptContent = "sh .teamcity/weirkey.sh"' in kts
    assert 'password("env.WEIRKEY_RUNNER_TOKEN", "credentialsJSON:' in kts
    assert 'password("env.WEIRKEY_RUN_KEY", "", display = ParameterDisplay.HIDDEN)' in kts
    assert "executionTimeoutMin = 1440" in kts
    script = (root / "weirkey.sh").read_text()
    assert "%" not in script.replace("'%s'", ""), "TeamCity would substitute %parameters%"
    # A fresh venv in the build's own temporary directory, with only the hashed wheels.
    assert 'python3 -m venv "$tmp/venv"' in script and 'tmp="$(mktemp -d)"' in script
    assert HASHED_INSTALL in " ".join(script.split()), "install hashed pins"
    assert "weirkey==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(r'WEIRKEY_API_URL=https://\S+ "\$tmp/venv/bin/weirkey" terraform run', last)
    assert """trap 'rm -rf "$tmp"' EXIT""" in script
    assert 'export PLANFILE="$tmp/weirkey.tfplan"' in script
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
