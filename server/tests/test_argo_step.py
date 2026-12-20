"""The Argo Workflows step template, its script run against a real server."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from weirkey import cli
from weirkey.client import Client

from .test_cli import FixedPolicy

EXAMPLES = Path(__file__).parents[2] / "examples" / "argo-workflows"
TEMPLATE = yaml.safe_load((EXAMPLES / "weirkey-request-access.yaml").read_text())
(STEP,) = TEMPLATE["spec"]["templates"]
GATE_FAILED = "weirkey gate failed; its error is above"


@pytest.fixture
def step(app, make_actor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):  # type: ignore[no-untyped-def]
    dev = make_actor("dev")
    api = TestClient(app, headers={"Authorization": f"Bearer {dev['token']}"})
    monkeypatch.setattr(cli, "make_client", lambda: Client(http=api))
    out_dir = tmp_path / "out"
    defaults = {p["name"]: p.get("default") for p in STEP["inputs"]["parameters"]}

    def run(**inputs: str) -> tuple[Any, dict[str, str]]:
        values = {**defaults, "weirkey-package": "", **inputs}
        for var in STEP["script"]["env"]:
            if "value" in var:
                value = var["value"]
                if value.startswith("{{inputs.parameters."):
                    value = values[value.removeprefix("{{inputs.parameters.").rstrip("}")]
                monkeypatch.setenv(var["name"], value)
        monkeypatch.setenv("WK_OUT", str(out_dir))
        try:
            exec(STEP["script"]["source"], {"__name__": "__main__"})  # noqa: S102
            code: Any = 0
        except SystemExit as exc:
            code = exc.code
        out = {p.name: p.read_text() for p in out_dir.glob("*")}
        return code, out

    return run


def scale(staging: dict[str, Any], **kw: str) -> dict[str, str]:
    return {
        "text": "scale web",
        "system": staging["id"],
        "action": "kubernetes.scale",
        "resources": "deployment/web\n deployment/api \n",
        "params": '{"replicas": 3}',
        "justification": "workflow training-x7",
        **kw,
    }


def test_template_shape() -> None:
    assert TEMPLATE["kind"] == "WorkflowTemplate"
    outputs = {p["name"]: p["valueFrom"]["path"] for p in STEP["outputs"]["parameters"]}
    assert outputs == {"request-id": "/tmp/weirkey/request-id", "status": "/tmp/weirkey/status"}  # noqa: S108
    env = {v["name"]: v for v in STEP["script"]["env"]}
    assert env["WEIRKEY_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "weirkey", "key": "token"}
    assert env["WK_OUT"]["value"] == "/tmp/weirkey"  # noqa: S108
    assert "{{" not in STEP["script"]["source"]  # inputs never reach the source
    workflow = yaml.safe_load((EXAMPLES / "training.yaml").read_text())
    task = workflow["spec"]["templates"][0]["dag"]["tasks"][0]
    assert task["templateRef"] == {"name": "weirkey-request-access", "template": "request-access"}
    given = {p["name"] for p in task["arguments"]["parameters"]}
    assert given <= set(env_input_names())


def env_input_names() -> list[str]:
    return [p["name"] for p in STEP["inputs"]["parameters"]]


def test_approved(app, step, staging: dict[str, Any], client: TestClient, capsys) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("allow")
    code, out = step(**scale(staging))
    logged = json.loads(capsys.readouterr().out)
    assert set(logged) == {"id", "status", "system_id", "scope", "policy"}
    assert code == 0 and out["status"] == "approved"
    req = client.get(f"/v1/requests/{out['request-id']}").json()
    assert req["scope"]["resources"] == ["deployment/web", "deployment/api"]
    assert req["scope"]["params"] == {"replicas": 3}
    assert req["justification"] == "workflow training-x7"


def test_denied(app, step, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("deny")
    code, out = step(**scale(staging))
    assert "is denied, not approved" in code and out["status"] == "denied"


def test_undecided_is_cancelled(step, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    code, out = step(**scale(staging, timeout="0"))
    assert "is cancelled, not approved" in code and out["status"] == "cancelled"


def test_unscoped_fails(step, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    code, out = step(text="give me something", execute="true")
    assert code == GATE_FAILED and out == {
        "request-id": "",
        "status": "",
    }
    (req,) = client.get("/v1/requests").json()
    assert req["status"] == "cancelled"


def test_execute_must_complete(app, step, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("allow")
    code, _ = step(**scale(staging, execute="true"))
    assert code == GATE_FAILED


def test_scope_without_an_action_is_refused(step, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    code, _ = step(text="scale web", resources="deployment/web", execute="true")
    assert code and client.get("/v1/requests").json() == []


def test_text_may_start_with_a_dash(app, step, staging: dict[str, Any], client: TestClient) -> None:  # type: ignore[no-untyped-def]
    app.state.policy = FixedPolicy("allow")
    code, out = step(**scale(staging, text="- scale web\n- for training"))
    assert code == 0
    assert client.get(f"/v1/requests/{out['request-id']}").json()["raw_text"].startswith("- scale")


def test_params_must_be_an_object(step, staging: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    code, _ = step(**scale(staging, params="[1]"))
    assert code == "params must be a JSON object"
