import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from weirkey import Client, WeirkeyError
from weirkey.langchain_tools import WEIRKEY_INSTRUCTIONS, weirkey_tools


@pytest.fixture
def connect(app):  # type: ignore[no-untyped-def]
    def _connect(token: str) -> Client:
        return Client(http=TestClient(app, headers={"Authorization": f"Bearer {token}"}))

    return _connect


@pytest.fixture
def tools(connect, make_actor, staging) -> dict[str, BaseTool]:  # type: ignore[no-untyped-def]
    owner = make_actor("dev")
    agent = make_actor("deploy-bot", kind="agent", owner_id=owner["id"])
    return {t.name: t for t in weirkey_tools(lambda: connect(agent["token"]))}


@pytest.fixture(autouse=True)
def creds_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WEIRKEY_CREDENTIALS_DIR", str(tmp_path / "creds"))
    return tmp_path / "creds"


def test_same_tools_as_the_mcp_server(tools: dict[str, BaseTool]) -> None:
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
    assert set(request.args) == {"request", "system", "justification", "wait_seconds"}
    assert "approve" in WEIRKEY_INSTRUCTIONS


def test_include_picks_tools(connect) -> None:  # type: ignore[no-untyped-def]
    picked = weirkey_tools(lambda: connect("x"), include=["request_access", "check_request"])
    assert [t.name for t in picked] == ["request_access", "check_request"]
    with pytest.raises(ValueError, match="approve_request"):
        weirkey_tools(include=["approve_request"])


def test_request_check_and_cancel(tools: dict[str, BaseTool]) -> None:
    req = tools["request_access"].invoke({"request": "restart the payments pods in staging"})
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert "human must approve" in req["next"]
    assert tools["list_my_requests"].invoke({})[0]["id"] == req["id"]
    assert tools["cancel_request"].invoke({"request_id": req["id"]})["status"] == "cancelled"
    assert tools["check_request"].invoke({"request_id": req["id"]})["status"] == "cancelled"


def test_tool_call_from_a_model(
    tools: dict[str, BaseTool], connect, make_actor, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """The path an agent takes: a model's tool call in, a ToolMessage with JSON content out."""
    lead = connect(make_actor("lead")["token"])
    req = tools["request_access"].invoke({"request": "restart the payments pods in staging"})
    monkeypatch.setattr("weirkey.client.time.sleep", lambda _: lead.approve(req["id"], "go"))
    call = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "check_request",
                "args": {"request_id": req["id"], "wait_seconds": 30},
                "id": "call-1",
            }
        ],
    ).tool_calls[0]
    message = tools["check_request"].invoke(call)
    assert isinstance(message, ToolMessage) and message.tool_call_id == "call-1"
    done = json.loads(str(message.content))
    assert done["status"] == "approved"
    assert done["approvals"] == [{"verdict": "approve", "comment": "go"}]


def test_api_errors_go_back_to_the_model(
    tools: dict[str, BaseTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Client, rid: str) -> dict[str, str]:
        raise WeirkeyError("409: request is not approved", 409)

    monkeypatch.setattr(Client, "credentials", refuse)
    assert tools["get_credentials"].invoke({"request_id": "abcdef01"}) == (
        "409: request is not approved"
    )
    assert list(creds_dir.iterdir()) == []


def test_credentials_stay_out_of_the_model(
    tools: dict[str, BaseTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out: dict[str, Any] = tools["get_credentials"].invoke({"request_id": "abcdef0123456789"})
    assert "SECRET" not in str(out)
    assert Path(out["kubeconfig_path"]).read_text() == "SECRET"


def test_langgraph_tool_node(tools: dict[str, BaseTool]) -> None:
    """A hand-built LangGraph graph: a model node's tool calls run through ToolNode."""

    def model(state: MessagesState) -> dict[str, list[AIMessage]]:
        if isinstance(state["messages"][-1], ToolMessage):
            return {"messages": [AIMessage(content="done")]}
        calls = [
            {"name": "request_access", "args": {"request": "restart payments"}, "id": "c1"},
            {"name": "get_credentials", "args": {"request_id": "abcdef01"}, "id": "c2"},
        ]
        return {"messages": [AIMessage(content="", tool_calls=calls)]}

    graph = StateGraph(MessagesState)
    graph.add_node("model", model)
    graph.add_node("tools", ToolNode(list(tools.values())))
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", tools_condition)
    graph.add_edge("tools", "model")
    out = graph.compile().invoke({"messages": [("user", "restart payments in staging")]})
    results = {m.tool_call_id: m for m in out["messages"] if isinstance(m, ToolMessage)}
    assert json.loads(str(results["c1"].content))["status"] == "pending_approval"
    assert results["c2"].status == "error"
    assert str(results["c2"].content).startswith("404")
    assert out["messages"][-1].content == "done"
