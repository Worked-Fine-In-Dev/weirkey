"""The generic pipeline step (Azure ML, SageMaker), run against a real server."""

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from weirkey import cli, pipeline_step
from weirkey.client import Client
from weirkey.pipeline_step import AccessNotGranted, request_access

from .test_cli import FixedPolicy

AZUREML = Path(__file__).parents[2] / "examples" / "azureml"


@pytest.fixture
def as_dev(app, make_actor, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    api = TestClient(app, headers={"Authorization": f"Bearer {dev['token']}"})
    monkeypatch.setattr(cli, "make_client", lambda: Client(http=api))


def scale(staging: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "system": staging["id"],
        "action": "kubernetes.scale",
        "resources": ["deployment/web"],
        "params": {"replicas": 3},
        "justification": "pipeline run 7",
        **extra,
    }


def test_approved_returns_only_what_the_pipeline_needs(  # type: ignore[no-untyped-def]
    app,
    as_dev: None,
    staging: dict[str, Any],
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app.state.policy = FixedPolicy("allow")
    shown = request_access("scale web", **scale(staging))
    assert set(shown) == {"id", "status", "system_id", "scope", "policy"}
    assert json.loads(capsys.readouterr().out) == shown
    req = client.get(f"/v1/requests/{shown['id']}").json()
    assert req["status"] == "approved"
    assert req["scope"]["params"] == {"replicas": 3}
    assert req["justification"] == "pipeline run 7"


def test_denied_raises(app, as_dev: None, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("deny")
    with pytest.raises(AccessNotGranted, match="is denied, not approved"):
        request_access("scale web", **scale(staging))


def test_undecided_is_cancelled(as_dev: None, staging: dict[str, Any], client: TestClient) -> None:
    with pytest.raises(AccessNotGranted, match="is cancelled, not approved"):
        request_access("scale web", **scale(staging, timeout=0))
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_text_may_look_like_an_option(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], client: TestClient
) -> None:
    app.state.policy = FixedPolicy("allow")
    request_access("--execute", **scale(staging))
    (req,) = client.get("/v1/requests").json()
    assert req["raw_text"] == "--execute"
    assert req["status"] == "approved"


def test_command_line_writes_the_approval_for_the_next_step(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], client: TestClient, tmp_path: Path
) -> None:
    app.state.policy = FixedPolicy("allow")
    pipeline_step.main(
        [
            "--request=scale web and api",
            f"--system={staging['id']}",
            "--action=kubernetes.scale",
            "--resources=deployment/web, deployment/api",
            '--params=replicas=3,note=nightly,zones=["a","b"],app/tier=web,',
            "--execute=False",
            f"--output={tmp_path / 'approval'}",
        ]
    )
    written = json.loads((tmp_path / "approval" / "request.json").read_text())
    req = client.get(f"/v1/requests/{written['id']}").json()
    assert req["scope"]["resources"] == ["deployment/web", "deployment/api"]
    assert req["scope"]["params"] == {
        "replicas": 3,
        "note": "nightly",
        "zones": ["a", "b"],
        "app/tier": "web",
    }


def test_command_line_failure_writes_nothing(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], tmp_path: Path
) -> None:
    app.state.policy = FixedPolicy("deny")
    with pytest.raises(SystemExit, match="is denied"):
        pipeline_step.main(
            [
                "--request=x",
                f"--system={staging['id']}",
                "--action=kubernetes.scale",
                "--resources=deployment/web",
                f"--output={tmp_path / 'approval'}",
            ]
        )
    assert not (tmp_path / "approval").exists()


@pytest.mark.parametrize("bad", [["--execute=maybe"], ["--params=replicas"]])
def test_command_line_usage_errors(bad: list[str], client: TestClient) -> None:
    with pytest.raises(SystemExit) as exc:
        pipeline_step.main(["--request=x", *bad])
    assert exc.value.code == 2
    assert client.get("/v1/requests").json() == []


def test_azureml_component_passes_every_input() -> None:
    component = yaml.safe_load((AZUREML / "request_access.yml").read_text())
    command = component["command"]
    used = set(re.findall(r"\$\{\{inputs\.(\w+)\}\}", command))
    assert used == set(component["inputs"])
    for name, spec in component["inputs"].items():
        optional = f"$[[--{name} '${{{{inputs.{name}}}}}']]" in command
        assert optional == bool(spec.get("optional")), name
    assert "--output ${{outputs.approval}}" in command
    pip = component["environment"]["conda_file"]["dependencies"][-1]["pip"]
    assert pip == ["weirkey[azure]"]


def test_azureml_pipeline_waits_for_the_approval() -> None:
    pipeline = yaml.safe_load((AZUREML / "pipeline.yml").read_text())
    request = pipeline["jobs"]["request_gpus"]
    component = yaml.safe_load((AZUREML / "request_access.yml").read_text())
    assert set(request["inputs"]) <= set(component["inputs"])
    assert request["limits"]["timeout"] > request["inputs"]["timeout"]
    assert set(request["environment_variables"]) >= {"WEIRKEY_API_URL", "WEIRKEY_TOKEN_SECRET"}
    train = pipeline["jobs"]["train"]["inputs"]["approval"]
    assert train == "${{parent.jobs.request_gpus.outputs.approval}}"


def test_sagemaker_example() -> None:
    src = (Path(__file__).parents[2] / "examples" / "sagemaker" / "pipeline.py").read_text()
    steps = {
        f.name: {k.arg: k.value for k in d.keywords}
        for f in ast.parse(src).body
        if isinstance(f, ast.FunctionDef)
        for d in f.decorator_list
        if isinstance(d, ast.Call) and getattr(d.func, "id", None) == "step"
    }
    assert set(steps) == {"request_gpus", "train"}
    ask = ast.unparse(
        next(f for f in ast.parse(src).body if getattr(f, "name", "") == "request_gpus")
    )
    timeout = int(re.search(r"timeout=(\d+)", ask)[1])  # type: ignore[index]
    assert ast.literal_eval(steps["request_gpus"]["max_runtime_in_seconds"]) > timeout
    assert "train(request_gpus())" in src


def test_runs_off_the_main_thread(app, as_dev: None, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    from concurrent.futures import ThreadPoolExecutor

    app.state.policy = FixedPolicy("allow")
    with ThreadPoolExecutor(1) as pool:  # how Prefect runs submitted tasks
        shown = pool.submit(request_access, "scale web", **scale(staging)).result()
    assert shown["status"] == "approved"


def test_cancelled_when_the_orchestrator_stops_the_step(
    as_dev: None, staging: dict[str, Any], client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stopped(BaseException):  # like Dagster's DagsterExecutionInterruptedError
        pass

    def stop(seconds: float) -> None:
        raise Stopped

    monkeypatch.setattr("weirkey.client.time.sleep", stop)
    with pytest.raises(Stopped):
        request_access("scale web", **scale(staging))
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_side_by_side_steps_each_get_their_own_result(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    app.state.policy = FixedPolicy("allow")
    real = cli._await_decision

    def overlapping(*args: Any) -> dict[str, Any]:
        time.sleep(0.2)
        return real(*args)

    monkeypatch.setattr(cli, "_await_decision", overlapping)
    with ThreadPoolExecutor(4) as pool:  # a Prefect thread pool running four requests at once
        futures = [
            pool.submit(request_access, f"scale web {i}", **scale(staging)) for i in range(4)
        ]
        shown = [f.result() for f in futures]
    assert {s["status"] for s in shown} == {"approved"}
    assert len({s["id"] for s in shown}) == 4


def test_blank_scope_options_are_left_to_weirkey(  # type: ignore[no-untyped-def]
    app, as_dev: None, staging: dict[str, Any], client: TestClient
) -> None:
    app.state.policy = FixedPolicy("allow")
    shown = request_access("restart web", system="", action="", justification="")
    assert shown["status"] == "approved"
    req = client.get(f"/v1/requests/{shown['id']}").json()
    assert req["justification"] is None


def test_negative_timeout_is_refused(as_dev: None, client: TestClient) -> None:
    with pytest.raises(AccessNotGranted, match="its error is above"):
        request_access("scale web", timeout=-1)
    assert client.get("/v1/requests").json() == []
