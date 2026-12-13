import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agents import Agent, FunctionTool, Model, ModelResponse, Runner, Usage
from agents.tool_context import ToolContext
from fastapi.testclient import TestClient
from openai.types.responses import (
    ResponseFunctionToolCall,
    ResponseOutputMessage,
    ResponseOutputText,
)

from weirkey import Client, WeirkeyError
from weirkey.openai_agents import WEIRKEY_INSTRUCTIONS, weirkey_tools


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def tools(connect, make_actor, staging) -> dict[str, FunctionTool]:  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    agent = make_actor("deploy-bot", kind="agent", owner_id=owner["id"])
    return {t.name: t for t in weirkey_tools(lambda: connect(agent["token"]))}


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def call(tool: FunctionTool, **args: Any) -> Any:
    raw = json.dumps(args)
    ctx = ToolContext(context=None, tool_name=tool.name, tool_call_id="call-1", tool_arguments=raw)
    out = asyncio.run(tool.on_invoke_tool(ctx, raw))
    return json.loads(out) if out[:1] in "[{" else out


def test_same_tools_as_the_mcp_server(tools: dict[str, FunctionTool]) -> None:
    assert set(tools) == {
        "request_access",
        "check_request",
        "execute_change",
        "get_credentials",
        "cancel_request",
        "list_my_requests",
        "list_systems",
    }
    request = tools["request_access"]
    assert request.description.startswith("Ask for infrastructure access in plain language.")
    assert set(request.params_json_schema["properties"]) == {
        "request",
        "system",
        "justification",
        "wait_seconds",
    }
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_tools(connect) -> None:  # type: ignore[no-untyped-def]
    picked = weirkey_tools(lambda: connect("x"), include=["request_access", "check_request"])
    assert [t.name for t in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        weirkey_tools(include=["approve_request"])


def test_request_check_and_cancel(tools: dict[str, FunctionTool]) -> None:
    req = call(tools["request_access"], request="restart the payments pods in staging")
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert call(tools["list_my_requests"])[0]["id"] == req["id"]
    assert call(tools["cancel_request"], request_id=req["id"])["status"] == "cancelled"
    assert call(tools["check_request"], request_id=req["id"])["status"] == "cancelled"


def test_api_errors_go_back_to_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Client, rid: str) -> dict[str, str]:
        raise WeirkeyError("409: request is not approved", 409)

    monkeypatch.setattr(Client, "credentials", refuse)
    out = call(tools["get_credentials"], request_id="abcdef01")
    assert out == "Weirkey error: 409: request is not approved"
    assert list(creds_dir.iterdir()) == []


def test_other_errors_stay_hidden(
    tools: dict[str, FunctionTool], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Client, rid: str) -> dict[str, str]:
        raise RuntimeError("internal detail")

    monkeypatch.setattr(Client, "get", boom)
    out = call(tools["check_request"], request_id="abcdef01")
    assert "internal detail" not in out


def test_credentials_stay_out_of_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = call(tools["get_credentials"], request_id="abcdef0123456789")
    assert "SECRET" not in str(out)
    assert Path(out["kubeconfig_path"]).read_text() == "SECRET"


class ScriptedModel(Model):
    """Asks for access on the first turn, then answers with what the tool returned."""

    def __init__(self) -> None:
        self.seen: list[Any] = []

    async def get_response(self, system_instructions, input, *args, **kwargs):  # type: ignore[no-untyped-def,override]
        self.seen.append(input)
        if len(self.seen) == 1:
            out: Any = ResponseFunctionToolCall(
                type="function_call",
                id="fc-1",
                call_id="call-1",
                name="request_access",
                arguments=json.dumps({"request": "restart the payments pods in staging"}),
            )
        else:
            result = next(i for i in input if i.get("type") == "function_call_output")
            out = ResponseOutputMessage(
                type="message",
                id="msg-1",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(type="output_text", text=result["output"], annotations=[])
                ],
            )
        return ModelResponse(output=[out], usage=Usage(), response_id=None)

    def stream_response(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        raise NotImplementedError


def test_agent_run(tools: dict[str, FunctionTool]) -> None:
    """The path an agent takes: the Runner calls the tool and feeds its JSON back to the model."""
    model = ScriptedModel()
    agent = Agent(
        name="ops", instructions=WEIRKEY_INSTRUCTIONS, tools=list(tools.values()), model=model
    )
    result = Runner.run_sync(agent, "restart payments in staging")
    req = json.loads(result.final_output)
    assert req["status"] == "pending_approval"
    assert "human must approve" in req["next"]
