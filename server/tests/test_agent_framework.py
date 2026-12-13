import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from agent_framework import (
    Agent,
    BaseChatClient,
    ChatResponse,
    Content,
    FunctionInvocationLayer,
    FunctionTool,
    Message,
)
from fastapi.testclient import TestClient

from weirkey import Client, WeirkeyError
from weirkey.agent_framework import WEIRKEY_INSTRUCTIONS, weirkey_tools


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
    (out,) = asyncio.run(tool.invoke(arguments=args))
    return json.loads(out.text) if out.text[:1] in "[{" else out.text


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
    assert set(request.parameters()["properties"]) == {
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


def test_credentials_stay_out_of_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = call(tools["get_credentials"], request_id="abcdef0123456789")
    assert "SECRET" not in str(out)
    assert Path(out["kubeconfig_path"]).read_text() == "SECRET"


class ScriptedClient(FunctionInvocationLayer[Any], BaseChatClient[Any]):
    """Asks for access on the first turn, then answers with what the tool returned."""

    def _inner_get_response(  # type: ignore[override]
        self, *, messages: Sequence[Message], stream: bool, options: Any, **kwargs: Any
    ) -> Any:
        async def respond() -> ChatResponse:
            results = [c for m in messages for c in m.contents if c.type == "function_result"]
            if not results:
                call = Content.from_function_call(
                    "call-1",
                    "request_access",
                    arguments={"request": "restart the payments pods in staging"},
                )
                return ChatResponse(messages=Message("assistant", [call]))
            return ChatResponse(messages=Message("assistant", [str(results[0].result)]))

        return respond()


def test_agent_run(tools: dict[str, FunctionTool]) -> None:
    """The path an agent takes: the framework calls the tool and feeds its JSON back."""
    agent = Agent(ScriptedClient(), instructions=WEIRKEY_INSTRUCTIONS, tools=list(tools.values()))
    req = json.loads(asyncio.run(agent.run("restart payments in staging")).text)
    assert req["status"] == "pending_approval"
    assert "human must approve" in req["next"]


def test_other_errors_stay_hidden(
    tools: dict[str, FunctionTool], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Client, rid: str) -> dict[str, str]:
        raise RuntimeError("internal detail")

    monkeypatch.setattr(Client, "get", boom)

    class CheckClient(ScriptedClient):
        def _inner_get_response(self, *, messages: Sequence[Message], **kwargs: Any) -> Any:  # type: ignore[override]
            async def respond() -> ChatResponse:
                results = [c for m in messages for c in m.contents if c.type == "function_result"]
                if not results:
                    call = Content.from_function_call(
                        "call-1", "check_request", arguments={"request_id": "abcdef01"}
                    )
                    return ChatResponse(messages=Message("assistant", [call]))
                return ChatResponse(messages=Message("assistant", [str(results[0].result)]))

            return respond()

    agent = Agent(CheckClient(), tools=list(tools.values()))
    out = asyncio.run(agent.run("check abcdef01")).text
    assert "internal detail" not in out and "Error" in out
