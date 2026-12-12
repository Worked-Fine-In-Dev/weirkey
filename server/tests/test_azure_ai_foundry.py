import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from weirkey import Client
from weirkey.azure_ai_foundry import (
    WEIRKEY_INSTRUCTIONS,
    call_weirkey_tools,
    weirkey_function_tools,
)


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def call(name: str, arguments: str, call_id: str = "call-1") -> SimpleNamespace:
    """A `function_call` output item, as the Responses API returns it."""
    return SimpleNamespace(type="function_call", name=name, arguments=arguments, call_id=call_id)


@pytest.fixture
def run(connect, make_actor, staging):  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    agent = make_actor("deploy-bot", kind="agent", owner_id=owner["id"])

    def _run(name: str, **args: Any) -> Any:
        [out] = call_weirkey_tools([call(name, json.dumps(args))], lambda: connect(agent["token"]))
        assert out["type"] == "function_call_output"
        assert out["call_id"] == "call-1"
        return json.loads(out["output"])

    return _run


def test_same_tools_as_the_mcp_server() -> None:
    tools = weirkey_function_tools()
    assert [t.name for t in tools] == [
        "request_access",
        "check_request",
        "execute_change",
        "get_credentials",
        "cancel_request",
        "list_my_requests",
        "list_systems",
    ]
    request = tools[0].as_dict()
    assert request["type"] == "function"
    assert request["strict"] is False
    assert request["description"].startswith("Ask for infrastructure access in plain language.")
    params = request["parameters"]
    assert set(params["properties"]) == {"request", "system", "justification", "wait_seconds"}
    assert params["required"] == ["request"]
    assert params["additionalProperties"] is False
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_tools() -> None:
    picked = weirkey_function_tools(["request_access", "check_request"])
    assert [t.name for t in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        weirkey_function_tools(["approve_request"])


def test_request_check_and_cancel(run) -> None:  # type: ignore[no-untyped-def]
    req = run("request_access", request="restart the payments pods in staging")
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert run("list_my_requests")[0]["id"] == req["id"]
    assert run("cancel_request", request_id=req["id"])["status"] == "cancelled"
    assert run("check_request", request_id=req["id"])["status"] == "cancelled"


def test_wait_for_approval(run, connect, make_actor, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    lead = connect(make_actor("lead")["token"])
    req = run("request_access", request="restart payments in staging")
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(req["id"], "go"))
    done = run("check_request", request_id=req["id"], wait_seconds=30)
    assert done["status"] == "approved"


def test_other_items_are_left_alone(connect) -> None:  # type: ignore[no-untyped-def]
    items = [
        SimpleNamespace(type="message", content="hi"),
        call("get_weather", "{}"),
        call("approve_request", '{"request_id": "x"}'),
    ]
    assert call_weirkey_tools(items, lambda: connect("x")) == []
    excluded = [call("list_systems", "{}")]
    assert call_weirkey_tools(excluded, lambda: connect("x"), include=["request_access"]) == []


def test_errors_go_back_to_the_model(run, connect) -> None:  # type: ignore[no-untyped-def]
    out = run("execute_change", request_id="00000000-0000-0000-0000-000000000000")
    assert out["error"].startswith("Weirkey error: 404")
    assert "no parameter 'approver'" in run("list_systems", approver="me")["error"]
    [bad] = call_weirkey_tools([call("list_systems", "not json")], lambda: connect("x"))
    assert json.loads(bad["output"])["error"].startswith("Weirkey error:")


def test_credentials_stay_out_of_the_model(run, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = run("get_credentials", request_id="abcdef0123456789")
    assert "SECRET" not in json.dumps(out)
    assert Path(out["kubeconfig_path"]).read_text() == "SECRET"


def test_bad_arguments_fail_before_submitting(run) -> None:  # type: ignore[no-untyped-def]
    for wait in ("30", 1.5, True, [30]):
        out = run("request_access", request="restart payments in staging", wait_seconds=wait)
        assert out == {"error": "Weirkey error: wait_seconds must be an integer"}
    assert "must be a string" in run("request_access", request=5)["error"]
    assert run("list_my_requests") == []
    req = run("request_access", request="restart payments in staging", wait_seconds=None)
    assert req["status"] == "pending_approval"
