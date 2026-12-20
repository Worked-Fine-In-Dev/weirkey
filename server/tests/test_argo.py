import json
import re
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from kubernetes.client.exceptions import ApiException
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
from tests.test_teamcity import NOT_TEAMCITY
from weirkey import terraform_step
from weirkey_server.errors import ExecutorError, InvalidInputError
from weirkey_server.execution import Grant
from weirkey_server.models import utcnow
from weirkey_server.terraform import WORKSPACE, TerraformExecutor, pipeline
from weirkey_server.terraform.argo import INSTANCE_LABEL, Argo
from weirkey_server.terraform.pipeline import Runs

DASHBOARD = "https://argo.acme.example"
CONFIG = {
    "runner": "argo",
    "namespace": "ci",
    "template": "weirkey",
    "workspace": "live/pay",
}
RESULT_URL = DASHBOARD + "/workflows/ci/weirkey-x7k2p"
# The Workflow fields Argo's `templateReferencing: Strict` lets a Workflow set.
STRICT = {"arguments", "activeDeadlineSeconds", "shutdown", "workflowTemplateRef", "podGC"}
# Set by other CI systems, where these tests may run; the step reads the variables it exports.
NOT_ARGO = {**NOT_TEAMCITY, "BUILD_URL": None}


class FakeArgo:
    """The Kubernetes API with Argo, whose Workflow's step runs `weirkey terraform run`."""

    def __init__(self, app: Any, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[str] = []
        self.branch = "main"
        self.idle = False
        self.missing = False
        self.status: int | None = None
        self.error: Exception | None = None
        self.body: dict[str, Any] = {}
        tf = tmp / "terraform"
        tf.write_text(FAKE_TERRAFORM.format(python=sys.executable))
        tf.chmod(0o755)
        self.log = tmp / "tf.log"
        self.env: dict[str, str | None] = {
            **NOT_ARGO,
            "WEIRKEY_TERRAFORM": str(tf),
            "FAKE_TF_LOG": str(self.log),
            "PLANFILE": str(tmp / "plan.tfplan"),
            "GIT_COMMIT": "abc123",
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

    def get_namespaced_custom_object(self, *args: Any, **kw: Any) -> dict[str, Any]:
        assert args == ("argoproj.io", "v1alpha1", "ci", "workflowtemplates", "weirkey")
        assert kw["_request_timeout"]
        if self.error:
            raise self.error
        if self.missing:
            raise ApiException(status=404, reason="Not Found")
        return {"metadata": {"name": "weirkey"}}

    def create_namespaced_custom_object(self, *args: Any, **kw: Any) -> dict[str, Any]:
        group, version, ns, plural, body = args
        assert (group, version, ns, plural) == ("argoproj.io", "v1alpha1", "ci", "workflows")
        self.body = body
        spec = body["spec"]
        assert spec["workflowTemplateRef"] == {"name": "weirkey"}
        assert set(spec) <= STRICT, "Argo's templateReferencing: Strict would reject the Workflow"
        params = {p["name"]: p["value"] for p in spec["arguments"]["parameters"]}
        assert set(params) == {"revision", "weirkey-run-id", "weirkey-run-key", "weirkey-workspace"}
        assert params["revision"] == "main" and params["weirkey-workspace"] == "live/pay"
        self.calls.append("create")
        if self.status:
            raise ApiException(status=self.status, reason="admission webhook denied")
        if not self.idle:
            self.step(
                {
                    "WEIRKEY_RUN_ID": params["weirkey-run-id"],
                    "WEIRKEY_RUN_KEY": params["weirkey-run-key"],
                    "WEIRKEY_WORKSPACE": params["weirkey-workspace"],
                }
            )
        return {"metadata": {"name": "weirkey-x7k2p", "namespace": "ci"}}

    def patch_namespaced_custom_object(self, *args: Any, **kw: Any) -> dict[str, Any]:
        assert args == (
            "argoproj.io",
            "v1alpha1",
            "ci",
            "workflows",
            "weirkey-x7k2p",
            {"spec": {"shutdown": "Stop"}},
        )
        assert set(kw) == {"_request_timeout"}, "kubernetes<36 rejects other keywords"
        self.calls.append("cancel")
        return {}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], None]:
    offset = [timedelta()]
    monkeypatch.setattr(pipeline, "utcnow", lambda: utcnow() + offset[0])

    def sleep(_: float) -> None:
        offset[0] += timedelta(minutes=2)

    return sleep


@pytest.fixture
def fake(app, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock) -> FakeArgo:  # type: ignore[no-untyped-def]
    f = FakeArgo(app, tmp_path, monkeypatch)
    runs = Runs(app.state.session_factory, sleep=clock)
    argo = Argo(None, DASHBOARD + "/", runs, lambda plan: f)
    app.state.executors = {"terraform": TerraformExecutor({"argo": argo})}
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
    assert fake.body["spec"]["activeDeadlineSeconds"] == 86400
    assert fake.body["metadata"]["annotations"] == {"weirkey.dev/run": result["run"]}
    planned = next(e for e in events(client, rid) if e["event_type"] == "terraform.run_planned")
    assert planned["payload"]["commit"] == "abc123"


def test_plan_only_never_applies(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    assert ask.execute(ask("terraform.plan")).json()["status"] == "completed"
    assert "apply" not in fake.terraform_calls() and "cancel" not in fake.calls


def test_a_wrong_plan_is_refused_and_never_applied(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
    fake.env["FAKE_EXTRA"] = json.dumps(
        [{"address": "aws_instance.web", "change": {"actions": ["delete", "create"]}}]
    )
    r = ask.execute(ask())
    assert r.status_code == 502 and "apply" not in fake.terraform_calls()


def test_a_run_that_never_plans_is_cancelled(client, fake, ask) -> None:  # type: ignore[no-untyped-def]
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
    ("setup", "detail"),
    [
        ({"missing": True}, "ci has no Argo WorkflowTemplate weirkey"),
        ({"status": 403}, "Kubernetes refused Weirkey creating Argo Workflows in ci (403)"),
        ({"status": 400}, "admission webhook denied"),
        ({"error": OSError("connection refused")}, "Kubernetes request failed: OSError"),
    ],
)
def test_errors_free_the_workspace(client, fake, ask, setup, detail) -> None:  # type: ignore[no-untyped-def]
    for k, v in setup.items():
        setattr(fake, k, v)
    r = ask.execute(ask())
    assert r.status_code == 502 and detail in r.json()["detail"]
    assert "cancel" not in fake.calls
    fake.missing, fake.status, fake.error = False, None, None
    assert ask.execute(ask()).json()["status"] == "completed"


def test_no_dashboard_means_no_url(app, fake, ask) -> None:  # type: ignore[no-untyped-def]
    runner = app.state.executors["terraform"]._runners["argo"]
    runner._dashboard = None
    assert ask.execute(ask()).json()["execution"]["result"].get("url") is None


def test_needs_a_runner_token() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", CONFIG, scope, utcnow())
    ex = TerraformExecutor({"argo": Argo(None, None, None)})
    with pytest.raises(ExecutorError, match="WEIRKEY_RUNNER_TOKEN"):
        ex.run(g, ex.plan(g))


@pytest.mark.parametrize(
    "config",
    [
        {"namespace": None},
        {"namespace": "Ci"},
        {"namespace": "ci/x"},
        {"template": None},
        {"template": "a/b"},
        {"ref": "a..b"},
        {"ref": "-x"},
        {"instance_id": "a b"},
        {"instance_id": 1},
    ],
)
def test_config_is_checked(config: dict[str, Any]) -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    g = Grant("r", "infra", {**CONFIG, **config}, scope, utcnow())
    ex = TerraformExecutor({"argo": Argo(None, None, None)})
    with pytest.raises(InvalidInputError):
        ex.plan(g)


def test_every_cluster_shares_the_lock() -> None:
    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    argo = Argo(None, None, None)

    def repository(config: dict[str, Any]) -> str:
        return str(
            argo.describe(Grant("r", "infra", {**CONFIG, **config}, scope, utcnow()))["repository"]
        )

    # Contexts can name the same cluster, so their runs must not lock separately.
    assert repository({}) == repository({"in_cluster": True}) == repository({"context": "prod"})


def test_a_controller_instance_id_labels_the_workflow() -> None:
    created: dict[str, Any] = {}

    class Api:
        def get_namespaced_custom_object(self, *args: Any, **kw: Any) -> dict[str, Any]:
            return {}

        def create_namespaced_custom_object(self, *args: Any, **kw: Any) -> dict[str, Any]:
            created.update(args[4])
            return {"metadata": {"name": "weirkey-x7k2p"}}

    scope = {"action": "terraform.apply", "resources": ["a_b.c"]}
    argo = Argo(None, None, None, lambda plan: Api())
    plan = argo.describe(Grant("r", "infra", {**CONFIG, "instance_id": "prod"}, scope, utcnow()))
    argo._start({**plan, "workspace": "live/pay"}, "run", "key")
    assert created["metadata"]["labels"][INSTANCE_LABEL] == "prod"


HASHED_INSTALL = (
    '"$tmp/venv/bin/pip" install -q --require-hashes --only-binary :all: --no-deps'
    ' \\ -r "$tmp/src/weirkey-requirements.txt"'
)


def test_the_example_template() -> None:
    root = Path(__file__).parents[2]
    doc, role, binding = yaml.safe_load_all(
        (root / "examples/argo/workflow-template.yaml").read_text()
    )
    assert doc["apiVersion"] == "argoproj.io/v1alpha1" and doc["kind"] == "WorkflowTemplate"
    spec = doc["spec"]
    assert role["rules"] == [
        {
            "apiGroups": ["argoproj.io"],
            "resources": ["workflowtaskresults"],
            "verbs": ["create", "patch"],
        }
    ]
    assert binding["subjects"][0]["name"] == spec["serviceAccountName"]
    assert spec["serviceAccountName"] and spec["entrypoint"] == "weirkey"
    assert [p["name"] for p in spec["arguments"]["parameters"]] == [
        "revision",
        "weirkey-run-id",
        "weirkey-run-key",
        "weirkey-workspace",
    ]
    (template,) = spec["templates"]
    step = template["script"]
    env = {e["name"]: e for e in step["env"]}
    assert env["WEIRKEY_RUN_ID"]["value"] == "{{workflow.parameters.weirkey-run-id}}"
    assert env["WEIRKEY_RUN_KEY"]["value"] == "{{workflow.parameters.weirkey-run-key}}"
    # The token reaches the step as a file only the init container copied from the Secret.
    assert not any("valueFrom" in e for e in step["env"])
    (copy,) = template["initContainers"]
    secret = next(v["name"] for v in spec["volumes"] if "secret" in v)
    assert secret in [m["name"] for m in copy["volumeMounts"]]
    assert secret not in [m["name"] for m in step["volumeMounts"]]
    assert copy["command"][-1] == env["WEIRKEY_RUNNER_TOKEN_FILE"]["value"]
    script = step["source"]
    assert "{{" not in script, "Argo would substitute parameters into the script"
    # A fresh venv in the step's own temporary directory, with only the hashed wheels.
    assert 'python3 -m venv "$tmp/venv"' in script and 'tmp="$(mktemp -d)"' in script
    assert HASHED_INSTALL in " ".join(script.split()), "install hashed pins"
    assert "weirkey==" not in script
    last = script.rstrip().splitlines()[-1]
    assert re.fullmatch(r'WEIRKEY_API_URL=https://\S+ "\$tmp/venv/bin/weirkey" terraform run', last)
    assert """trap 'rm -rf "$tmp"' EXIT""" in script
    assert 'export PLANFILE="$tmp/weirkey.tfplan"' in script
    assert 'export BRANCH_NAME="$REVISION"' in script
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
