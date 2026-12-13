import asyncio
import inspect
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.genai import types

from weirkey import Client, WeirkeyError
from weirkey.google_adk import WEIRKEY_INSTRUCTIONS, weirkey_tools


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


class Scripted(BaseLlm):
    """Calls one tool on the first turn, then answers with the tool's result as JSON."""

    call: tuple[str, dict[str, Any]] = ("request_access", {})

    async def generate_content_async(  # type: ignore[override]
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        responses = [
            p.function_response
            for c in llm_request.contents
            for p in c.parts or []
            if p.function_response
        ]
        if responses:
            part = types.Part(text=json.dumps(responses[-1].response))
        else:
            part = types.Part.from_function_call(name=self.call[0], args=self.call[1])
        yield LlmResponse(content=types.Content(role="model", parts=[part]))


def run(tools: dict[str, FunctionTool], name: str, **args: Any) -> Any:
    """Has an agent call one tool, and returns what the tool sent back to the model."""
    model = Scripted(model="scripted", call=(name, args))
    agent = LlmAgent(
        name="ops", model=model, instruction=WEIRKEY_INSTRUCTIONS, tools=list(tools.values())
    )

    async def go() -> str:
        runner = InMemoryRunner(agent=agent, app_name="t")
        session = await runner.session_service.create_session(app_name="t", user_id="u")
        msg = types.Content(role="user", parts=[types.Part(text="go")])
        final = ""
        async for event in runner.run_async(user_id="u", session_id=session.id, new_message=msg):
            if event.is_final_response() and event.content and event.content.parts:
                final = event.content.parts[0].text or ""
        return final

    out = json.loads(asyncio.run(go()))
    return out.get("result", out)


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
    decl = request._get_declaration()
    assert decl is not None
    assert set(decl.parameters_json_schema["properties"]) == {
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
    req = run(tools, "request_access", request="restart the payments pods in staging")
    assert req["status"] == "pending_approval"
    assert req["scope"]["resources"] == ["deployment/payments"]
    assert "human must approve" in req["next"]
    assert run(tools, "list_my_requests")[0]["id"] == req["id"]
    assert run(tools, "cancel_request", request_id=req["id"])["status"] == "cancelled"
    assert run(tools, "check_request", request_id=req["id"])["status"] == "cancelled"


def test_api_errors_go_back_to_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Client, rid: str) -> dict[str, str]:
        raise WeirkeyError("409: request is not approved", 409)

    monkeypatch.setattr(Client, "credentials", refuse)
    out = run(tools, "get_credentials", request_id="abcdef01")
    assert out == {"error": "Weirkey error: 409: request is not approved"}
    assert list(creds_dir.iterdir()) == []


def test_credentials_stay_out_of_the_model(
    tools: dict[str, FunctionTool], creds_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        Client, "credentials", lambda self, rid: {"kubeconfig": "SECRET", "expires_at": "soon"}
    )
    out = run(tools, "get_credentials", request_id="abcdef0123456789")
    assert "SECRET" not in json.dumps(out)
    assert Path(out["kubeconfig_path"]).read_text() == "SECRET"


def test_tools_wait_off_the_event_loop(tools: dict[str, FunctionTool]) -> None:
    assert all(inspect.iscoroutinefunction(t.func) for t in tools.values())
