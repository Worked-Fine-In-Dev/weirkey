import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from llama_index.core.agent.workflow import FunctionAgent
from llama_index.core.llms import ChatMessage, MessageRole
from llama_index.core.llms.mock import MockFunctionCallingLLM
from llama_index.core.tools import FunctionTool, ToolSelection

from weirkey import Client, WeirkeyError
from weirkey.llama_index import WEIRKEY_INSTRUCTIONS, weirkey_tools


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def tools(connect, make_actor, staging) -> dict[str, FunctionTool]:  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    agent = make_actor("deploy-bot", kind="agent", owner_id=owner["id"])
    return {t.metadata.name or "": t for t in weirkey_tools(lambda: connect(agent["token"]))}


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def run(tools: dict[str, FunctionTool], name: str, **args: Any) -> str:
    """Has an agent call one tool, and returns what the tool sent back to the model."""

    def respond(messages: list[ChatMessage], **kwargs: Any) -> ChatMessage:
        if results := [m for m in messages if m.role == MessageRole.TOOL]:
            return ChatMessage(role=MessageRole.ASSISTANT, content=results[-1].content)
        call = ToolSelection(tool_id="call-1", tool_name=name, tool_kwargs=args)
        return ChatMessage(role=MessageRole.ASSISTANT, additional_kwargs={"tool_calls": [call]})

    agent = FunctionAgent(
        tools=list(tools.values()),
        llm=MockFunctionCallingLLM(response_generator=respond),
        system_prompt=WEIRKEY_INSTRUCTIONS,
    )

    async def go() -> str:
        return str((await agent.run("go")).response.content)

    return asyncio.run(go())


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
    request = tools["request_access"].metadata
    assert request.description.startswith("Ask for infrastructure access in plain language.")
    params = request.get_parameters_dict()
    assert set(params["properties"]) == {"request", "system", "justification", "wait_seconds"}
    assert params["required"] == ["request"]
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_tools(connect) -> None:  # type: ignore[no-untyped-def]
    picked = weirkey_tools(lambda: connect("x"), include=["request_access", "check_request"])
    assert [t.metadata.name for t in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        weirkey_tools(include=["approve_request"])


def test_request_check_and_cancel(tools: dict[str, FunctionTool]) -> None:
    req = json.loads(run(tools, "request_access", request="restart the payments pods in staging"))
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert "human must approve" in req["next"]
    assert json.loads(run(tools, "list_my_requests"))[0]["id"] == req["id"]
    assert json.loads(run(tools, "cancel_request", request_id=req["id"]))["status"] == "cancelled"
    assert json.loads(tools["check_request"].call(request_id=req["id"]).content)["status"] == (
        "cancelled"
    )


def test_wait_for_approval(
    tools: dict[str, FunctionTool], connect, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    lead = connect(make_actor("lead")["token"])
    req = json.loads(tools["request_access"].call(request="restart payments in staging").content)
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(req["id"], "go"))
    done = json.loads(run(tools, "check_request", request_id=req["id"], wait_seconds=30))
    assert done["status"] == "approved"
    assert done["approvals"] == [{"verdict": "approve", "comment": "go"}]


def test_api_errors_go_back_to_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Client, rid: str) -> dict[str, str]:
        raise WeirkeyError("409: request is not approved", 409)

    monkeypatch.setattr(Client, "credentials", refuse)
    out = run(tools, "get_credentials", request_id="abcdef01")
    assert out == "Weirkey error: 409: request is not approved"
    assert list(creds_dir.iterdir()) == []


def test_credentials_stay_out_of_the_model(
    tools: dict[str, FunctionTool], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = run(tools, "get_credentials", request_id="abcdef0123456789")
    assert "SECRET" not in out
    assert Path(json.loads(out)["kubeconfig_path"]).read_text() == "SECRET"
