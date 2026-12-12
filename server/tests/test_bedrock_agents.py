import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from weirkey import Client
from weirkey.bedrock_agents import TOOLS, WEIRKEY_INSTRUCTIONS, function_schema, make_handler


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def invoke(connect, make_actor, staging):  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    agent = make_actor("deploy-bot", kind="agent", owner_id=owner["id"])
    handler = make_handler(lambda: connect(agent["token"]))

    def _invoke(function: str, **params: Any) -> dict[str, Any]:
        """Calls the handler with the event Bedrock sends for a function action group."""
        event = {
            "messageVersion": "1.0",
            "agent": {"name": "ops", "id": "AGENT1", "alias": "TSTALIASID", "version": "DRAFT"},
            "inputText": "go",
            "sessionId": "s1",
            "actionGroup": "weirkey",
            "function": function,
            "parameters": [
                {"name": k, "type": "integer" if isinstance(v, int) else "string", "value": str(v)}
                for k, v in params.items()
            ],
            "sessionAttributes": {"team": "payments"},
            "promptSessionAttributes": {},
        }
        out = handler(event, None)
        assert out["messageVersion"] == "1.0"
        assert out["sessionAttributes"] == {"team": "payments"}
        assert out["response"]["actionGroup"] == "weirkey"
        assert out["response"]["function"] == function
        return out["response"]["functionResponse"]  # type: ignore[no-any-return]

    return _invoke


def body(response: dict[str, Any]) -> Any:
    return json.loads(response["responseBody"]["TEXT"]["body"])


def test_schema_fits_bedrock_limits() -> None:
    functions = function_schema()["functions"]
    assert [f["name"] for f in functions] == list(TOOLS)
    assert "get_credentials" not in TOOLS
    for f in functions:
        assert re.fullmatch(r"([0-9a-zA-Z][_-]?){1,100}", f["name"])
        assert 0 < len(f["description"]) <= 1200
        assert len(f["parameters"]) <= 5
        for p in f["parameters"].values():
            assert p["type"] in {"string", "number", "integer", "boolean", "array"}
            assert 0 < len(p["description"]) <= 500
    request = functions[0]
    assert request["description"].startswith("Ask for infrastructure access in plain language.")
    assert request["parameters"]["request"]["required"] is True
    assert request["parameters"]["wait_seconds"] == {
        "type": "integer",
        "description": request["parameters"]["wait_seconds"]["description"],
        "required": False,
    }
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_functions() -> None:
    picked = function_schema(["request_access", "check_request"])["functions"]
    assert [f["name"] for f in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        function_schema(["approve_request"])
    with pytest.raises(ValueError, match="inside the Lambda"):
        make_handler(include=["get_credentials"])


def test_request_check_and_cancel(invoke) -> None:  # type: ignore[no-untyped-def]
    resp = invoke("request_access", request="restart the payments pods in staging")
    assert "responseState" not in resp
    req = body(resp)
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert body(invoke("list_my_requests"))[0]["id"] == req["id"]
    assert body(invoke("cancel_request", request_id=req["id"]))["status"] == "cancelled"
    assert body(invoke("check_request", request_id=req["id"]))["status"] == "cancelled"


def test_wait_for_approval(invoke, connect, make_actor, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    lead = connect(make_actor("lead")["token"])
    req = body(invoke("request_access", request="restart payments in staging"))
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(req["id"], "go"))
    done = body(invoke("check_request", request_id=req["id"], wait_seconds=30))
    assert done["status"] == "approved"
    assert done["approvals"] == [{"verdict": "approve", "comment": "go"}]


def test_errors_reprompt_the_model(invoke) -> None:  # type: ignore[no-untyped-def]
    resp = invoke("execute_change", request_id="00000000-0000-0000-0000-000000000000")
    assert resp["responseState"] == "REPROMPT"
    assert body(resp)["error"].startswith("Weirkey error: 404")
    resp = invoke("check_request", request_id="x", wait_seconds="soon")
    assert resp["responseState"] == "REPROMPT"
    resp = invoke("check_request", request_id="x", approver="me")
    assert resp["responseState"] == "REPROMPT"
    assert "no parameter 'approver'" in body(resp)["error"]


def test_no_approve_or_credentials(invoke, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    for name in ("approve_request", "get_credentials"):
        resp = invoke(name, request_id="x")
        assert resp["responseState"] == "FAILURE"
    assert not (tmp_path / "creds").exists()
